"""按「搜索热度」优先预生成缩略图。

为什么不能按时间盲抓：
  库里有 12 万张 image/video，全抓要 30+ 小时，而且大概率抓了一堆
  永远搜不到的内容。用户搜「写真」时命中的是**排序靠前**的那批，
  缩略图应该优先覆盖它们。

做法：
  1. 取一组代表性查询（覆盖常见类目）
  2. 对每个查询调本地 API 拿 top-N 结果
  3. 只给「最终会排在前面」的消息抓缩略图

好处：同样抓 500 张，命中率从 0% 提到接近 100%。

用法（需先起服务，默认 :8080）：
    python3 fetch_thumbs_smart.py --port 8080 --per-query 40
    python3 fetch_thumbs_smart.py --port 18083 --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 覆盖面按「前端分类条 + 常见搜索词」铺，不是随便列几个词。
# 每加一个词，就等于多覆盖一批会排到首页的卡片。
QUERIES = [
    "游戏", "破解", "软件", "视频", "写真", "漫画", "小说", "音乐",
    "露出", "吃瓜", "汉化", "apk", "cosplay", "里番", "无码", "slg",
    "rpg", "asmr", "壁纸", "福利",
    # 第一轮没覆盖到的高频词（按分类条补）
    "成人", "单机", "番剧", "本子", "节点", "网红", "套图", "自拍",
    "网盘", "绝区零", "原神", "崩坏", "安卓", "mod", "dlc", "合集",
    # 第三轮：把上一轮测出「有图但没缩略图」的查询补齐
    "mp4", "内购", "崩三", "星穹", "鸣潮", "碧蓝", "nikke", "vam",
    "mmd", "3d", "无修", "中出", "巨乳", "黑丝", "调教", "母狗",
]

OUT = Path(os.environ.get("TGSEARCH_THUMBS", "~/tgdata/thumbs")).expanduser()

# 「这条消息 Telegram 端就没有缩略图」的标记目录。
#
# 为什么要单独记：部分频道（如「二次元动漫的福音」）上传的视频 document.thumbs
# 为空，download_media(thumb=-1) 直接返回 0 字节。这不是网络失败，重试一万次
# 也是 0 字节；而原文件动辄 200-900 MB，绝不能为了出图去下整片。
# 记成标记后：1) 不再重复尝试 2) 前端直接走分类图标兜底。
NOTHUMB = OUT.parent / "nothumb"


def cred(name: str) -> str:
    for p in (Path(f"~/.config/tgmirror/{name}").expanduser(),
              Path(os.environ.get(f"TGMIRROR_{name.upper()}_FILE", "/nonexistent"))):
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            pass
    return os.environ.get(f"TGMIRROR_{name.upper()}", "").strip()


def collect_targets(port: int, per_query: int) -> list[tuple[str, int]]:
    """从真实搜索结果里取待抓的消息。去重保序。"""
    seen: set[tuple[str, int]] = set()
    out: list[tuple[str, int]] = []
    for q in QUERIES:
        u = f"http://127.0.0.1:{port}/api/search?q={urllib.parse.quote(q)}"
        try:
            with urllib.request.urlopen(u, timeout=10) as r:
                d = json.loads(r.read())
        except Exception as e:
            print(f"  {q}: {e}")
            continue
        n = 0
        for h in d.get("hits", [])[:per_query]:
            if h.get("mime_class") not in ("image", "video"):
                continue
            key = (h["channel"], h["msg_id"])
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
            n += 1
        print(f"  {q:<10} +{n:>3}  (累计 {len(out)})")
    return out


def shrink(raw: bytes, max_edge: int = 320, quality: int = 78) -> bytes:
    try:
        from PIL import Image
    except ImportError:
        return raw
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        if max(w, h) > max_edge:
            s = max_edge / max(w, h)
            im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
        got = buf.getvalue()
        return got if len(got) < len(raw) else raw
    except Exception:
        return raw


async def run(port: int, per_query: int, dry: bool, delay: float,
              session: Path, limit: int) -> int:
    print("=== 从搜索结果收集目标 ===")
    targets = collect_targets(port, per_query)
    todo = [(c, m) for c, m in targets
            if not (OUT / f"{c}_{m}.jpg").is_file()
            and not (NOTHUMB / f"{c}_{m}").is_file()]
    print(f"\n目标 {len(targets)} 条，缺缩略图 {len(todo)} 条")
    if limit:
        todo = todo[:limit]
        print(f"按 --limit 截到 {len(todo)} 条")
    if dry or not todo:
        return 0

    api_id, api_hash = cred("api_id"), cred("api_hash")
    if not (api_id.isdigit() and api_hash and session.is_file()):
        print("缺少凭据或 session", file=sys.stderr)
        return 1

    tmpdir = Path(tempfile.mkdtemp(prefix="thumb-sess-"))
    sess_copy = tmpdir / "ro.session"
    shutil.copyfile(session, sess_copy)

    from telethon import TelegramClient
    from telethon.errors import TypeNotFoundError

    OUT.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(sess_copy), int(api_id), api_hash)
    await client.connect()
    ok = fail = skip = 0
    t0 = time.time()
    try:
        if not await client.is_user_authorized():
            print("session 未授权", file=sys.stderr)
            return 1
        by_ch: dict[str, list[int]] = {}
        for cid, mid in todo:
            by_ch.setdefault(cid, []).append(mid)

        for cid, ids in by_ch.items():
            try:
                ent = await client.get_entity(int(cid))
            except Exception as e:
                print(f"  {cid}: entity 解析失败 {e}")
                fail += len(ids)
                continue
            for i in range(0, len(ids), 50):
                chunk = ids[i:i + 50]
                try:
                    msgs = await client.get_messages(ent, ids=chunk)
                except TypeNotFoundError as e:
                    print(f"    schema 不兼容，跳过 {len(chunk)}: {e}")
                    fail += len(chunk)
                    continue
                except Exception as e:
                    print(f"    批取失败: {e}")
                    fail += len(chunk)
                    continue
                for mid, msg in zip(chunk, msgs):
                    if not msg or not msg.media:
                        # 无媒体：同样不会变成有图，直接标记
                        NOTHUMB.mkdir(parents=True, exist_ok=True)
                        (NOTHUMB / f"{cid}_{mid}").touch()
                        skip += 1
                        continue
                    try:
                        buf = io.BytesIO()
                        got = await client.download_media(msg, file=buf, thumb=-1)
                        raw = got.getvalue() if hasattr(got, "getvalue") else buf.getvalue()
                        if not raw:
                            # 0 字节 = 该文档没有内嵌缩略图，不是错误。
                            # 绝不下原文件补：单个视频可达 900 MB。
                            NOTHUMB.mkdir(parents=True, exist_ok=True)
                            (NOTHUMB / f"{cid}_{mid}").touch()
                            skip += 1
                            continue
                        (OUT / f"{cid}_{mid}.jpg").write_bytes(shrink(raw))
                        ok += 1
                    except Exception:
                        fail += 1
                    if delay:
                        await asyncio.sleep(delay)
                print(f"  {cid}: {ok} 成功 / {skip} 无预览图 / {fail} 失败"
                      f"  ({time.time()-t0:.0f}s)",
                      flush=True)
    finally:
        await client.disconnect()
        shutil.rmtree(tmpdir, ignore_errors=True)

    size = sum(f.stat().st_size for f in OUT.glob("*.jpg"))
    print(f"\n完成：{ok} 张成功，{skip} 条无预览图（已标记跳过），{fail} 失败，"
          f"共 {size/1048576:.1f} MiB，{time.time()-t0:.0f}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--per-query", type=int, default=40)
    ap.add_argument("--limit", type=int, default=600)
    ap.add_argument("--delay", type=float, default=0.3)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--session", default="~/.local/share/tgmirror/sessions/default.session")
    a = ap.parse_args()
    return asyncio.run(run(a.port, a.per_query, a.dry_run, a.delay,
                           Path(a.session).expanduser(), a.limit))


if __name__ == "__main__":
    sys.exit(main())
