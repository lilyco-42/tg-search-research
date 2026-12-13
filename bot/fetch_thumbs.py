"""批量预生成消息缩略图，存成 <channel>_<msg>.jpg。

为什么预生成而不是实时取：
  板子上没有 Telegram session，且实时取图要 1-3 秒/张，手机端体验差。
  预生成后 /img/ 直接读本地文件，毫秒级返回，板子完全自包含。

session 用法：
  复制一份 session 到临时目录再用，**不占用原文件**（原文件正被 stream 进程持有）。
  Telethon 允许多连接共用同一 auth key，但这里仍然单连接、低速率，避免触发风控。

用法：
    python3 fetch_thumbs.py --limit 50            # 先试 50 张
    python3 fetch_thumbs.py                       # 全部
    python3 fetch_thumbs.py --only -1001847860247  # 只做某频道
    python3 fetch_thumbs.py --dry-run             # 只统计
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

DATA = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
# 优先用 collect.py 产出的 tgsearch.db；兼容旧的 catalog.db 布局
_TGSEARCH_DB = Path(os.environ.get("TGSEARCH_DB", "~/tgdata/tgsearch.db")).expanduser()
CATALOG = _TGSEARCH_DB if _TGSEARCH_DB.is_file() else DATA / "index" / "catalog.db"
OUT = Path(os.environ.get("TGSEARCH_THUMBS", "~/.cache/tgsearch-thumbs")).expanduser()
SESSION = DATA / "sessions" / "default.session"


def cred(name: str) -> str:
    for p in (Path(f"~/.config/tgmirror/{name}").expanduser(),
              Path(os.environ.get(f"TGMIRROR_{name.upper()}_FILE", "/nonexistent"))):
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            pass
    return os.environ.get(f"TGMIRROR_{name.upper()}", "").strip()


def candidates(only: str | None) -> list[tuple[str, int]]:
    """只挑有缩略图潜力的：image / video，且没有现成缓存。"""
    conn = sqlite3.connect(f"file:{CATALOG}?mode=ro", uri=True)
    sql = ("SELECT channel, id FROM messages "
           "WHERE mime_class IN ('image','video') ")
    args: list = []
    if only:
        sql += "AND channel=? "
        args.append(only)
    sql += "ORDER BY date_ts DESC"
    rows = [(r[0], r[1]) for r in conn.execute(sql, args)]
    conn.close()
    return [r for r in rows if not (OUT / f"{r[0]}_{r[1]}.jpg").is_file()]


def shrink(raw: bytes, max_edge: int = 320, quality: int = 78) -> bytes:
    """把大图缩成卡片能用的尺寸。

    为什么必须缩：Telethon 的 thumb=-1 返回的是原始尺寸（实测 1651x921 / 223 KiB），
    56px 的卡片位置放这个纯属浪费 —— 1,393 张就是 300+ MiB，板子只剩 1.7 GiB。
    缩到 320px 长边后单张约 10-20 KiB，总计约 20 MiB。

    没有 Pillow 就原样返回（功能优先于体积）。
    """
    try:
        from PIL import Image
    except ImportError:
        return raw
    try:
        im = Image.open(io.BytesIO(raw))
        im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > max_edge:
            scale = max_edge / max(w, h)
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                           Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        got = out.getvalue()
        # 极端情况（原图比缩略图还小）不要反而变大
        return got if len(got) < len(raw) else raw
    except Exception:
        return raw


async def run(only: str | None, limit: int, dry: bool, delay: float) -> int:
    todo = candidates(only)
    print(f"待处理 {len(todo)} 张（已有缓存 "
          f"{len(list(OUT.glob('*.jpg'))) if OUT.is_dir() else 0} 张）")
    if dry or not todo:
        return 0

    if limit:
        todo = todo[:limit]

    api_id, api_hash = cred("api_id"), cred("api_hash")
    if not (api_id.isdigit() and api_hash and SESSION.is_file()):
        print("缺少凭据或 session", file=sys.stderr)
        return 1

    # 复制 session：不碰原文件，避免和 stream 进程抢锁
    tmpdir = Path(tempfile.mkdtemp(prefix="thumb-sess-"))
    sess_copy = tmpdir / "ro.session"
    shutil.copyfile(SESSION, sess_copy)

    from telethon import TelegramClient
    from telethon.errors import TypeNotFoundError

    OUT.mkdir(parents=True, exist_ok=True)
    ok = fail = 0
    t0 = time.time()
    client = TelegramClient(str(sess_copy), int(api_id), api_hash)
    await client.connect()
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
                print(f"  {cid}: 无法解析 entity ({e})")
                fail += len(ids)
                continue
            print(f"  {cid}: {len(ids)} 张")
            # 分批取，一批 100 条，减少 API 往返
            for i in range(0, len(ids), 100):
                chunk = ids[i:i + 100]
                try:
                    msgs = await client.get_messages(ent, ids=chunk)
                except TypeNotFoundError as e:
                    # Telethon 与服务器 schema 版本不一致：这条消息用了未知
                    # 构造器（实测 ID 1b97dd66）。整批都不可解析，跳过但不中断。
                    print(f"    批次 schema 不兼容，跳过 {len(chunk)} 条: {e}")
                    fail += len(chunk)
                    continue
                except Exception as e:
                    print(f"    批取失败: {e}")
                    fail += len(chunk)
                    continue
                for mid, msg in zip(chunk, msgs):
                    if not msg or not msg.media:
                        fail += 1
                        continue
                    dest = OUT / f"{cid}_{mid}.jpg"
                    try:
                        buf = io.BytesIO()
                        got = await client.download_media(msg, file=buf, thumb=-1)
                        raw = got.getvalue() if hasattr(got, "getvalue") else buf.getvalue()
                        if not raw:
                            fail += 1
                            continue
                        dest.write_bytes(shrink(raw))
                        ok += 1
                    except Exception as e:
                        fail += 1
                        if fail <= 3:
                            print(f"    {mid} 失败: {e}")
                    if delay:
                        await asyncio.sleep(delay)
                print(f"    进度 {ok} 成功 / {fail} 失败  "
                      f"({time.time() - t0:.0f}s)")
    finally:
        await client.disconnect()
        shutil.rmtree(tmpdir, ignore_errors=True)

    size = sum(f.stat().st_size for f in OUT.glob("*.jpg"))
    print(f"\n完成：{ok} 张成功，{fail} 张失败，共 {size/2**20:.1f} MiB，"
          f"{time.time() - t0:.0f}s")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="只做某个频道 id")
    ap.add_argument("--limit", type=int, default=0, help="最多做 N 张（0=全部）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--delay", type=float, default=0.05, help="每张间隔秒数")
    a = ap.parse_args()
    return asyncio.run(run(a.only, a.limit, a.dry_run, a.delay))


if __name__ == "__main__":
    sys.exit(main())
