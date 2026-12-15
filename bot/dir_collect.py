"""公开频道目录采集：从已索引消息里的 `t.me/<username>` 链接解析公开频道元数据。

为什么这样做（合规边界）：
  - **不 join、不读消息**。只用 Telethon 的 `get_entity` / `GetFullChannelRequest`
    查公开资料（标题、用户名、类型、人数、简介），和用户点开 t.me 链接看到的是同一份
    公开信息。
  - 产出独立 sidecar `directory.json`，不写主库 `tgsearch.db`，服务启动时加载进内存；
    频道目录 `/api/channels` 把「已加入并建索引的频道」和「公开目录」合并展示，
    明确标注 `source: joined | directory`，不把未索引消息的频道伪装成可搜。
  - 结果按 `participants` 降序；请求之间串行 + 延迟，遇 FloodWait 等待后继续。

用法（板子上）：
    python3 dir_collect.py --db ~/tgs/tgsearch.db --out ~/tgs/directory.json \
        --proxy socks5://127.0.0.1:7897 --limit 400
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

LINK_RE = re.compile(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,31})")

# Telegram 系统保留 / 非频道用户名（t.me 设置页等）
SYSTEM_NAMES = {
    "telegram", "durov", "joinchat", "share", "proxy", "socks", "setlanguage",
    "addtheme", "addlist", "addstickers", "addemoji", "addemoji", "contact",
    "iv", "confirmphone", "login", "browser", "tg", "s", "c", "username",
    "channel", "chat", "group", "bot", "app", "addstickers", "boost",
}


def _cred(name: str) -> str:
    for p in (Path(f"~/.config/tgmirror/{name}").expanduser(),
              Path(os.environ.get(f"TGMIRROR_{name.upper()}_FILE", "/nonexistent"))):
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            pass
    return os.environ.get(f"TGMIRROR_{name.upper()}", "").strip()


def _session_copy() -> Path:
    src = Path("~/.local/share/tgmirror/sessions/default.session").expanduser()
    if not src.is_file():
        raise SystemExit(f"找不到 session：{src}")
    tmp = Path(tempfile.mkdtemp(prefix="tgdir-")) / "ro.session"
    shutil.copyfile(src, tmp)
    return tmp


def parse_proxy(url: str | None):
    if not url:
        return None
    u = urlparse(url)
    if u.scheme not in ("socks5", "socks4", "http"):
        raise SystemExit(f"不支持的代理协议：{url}")
    return (u.scheme, u.hostname, u.port or (1080 if u.scheme.startswith("socks") else 8080))


async def resolve_all(args, cands: list[tuple[str, int]], known: dict[str, dict], out_path: Path):
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.channels import GetFullChannelRequest

    api_id, api_hash = _cred("api_id"), _cred("api_hash")
    if not api_id.isdigit() or not api_hash:
        raise SystemExit("缺少 ~/.config/tgmirror/api_id / api_hash")

    sess = _session_copy()
    client = TelegramClient(str(sess), int(api_id), api_hash,
                            proxy=parse_proxy(args.proxy))
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("session 未授权")

    results: dict[str, dict] = dict(known)
    done = 0
    resolved = 0
    t0 = time.time()
    try:
        for name, links in cands:
            if name in results and results[name].get("status") == "ok":
                continue
            rec = {
                "username": name,
                "links": links,
                "status": "err",
                "error": "",
            }
            for attempt in range(2):
                try:
                    ent = await client.get_entity(name)
                    kind = type(ent).__name__
                    if kind == "Channel":
                        # 公开频道/超级群：拿人数与简介（公开资料）
                        try:
                            full = await client(GetFullChannelRequest(ent))
                            fc = full.full_chat
                            participants = int(getattr(fc, "participants_count", 0) or 0)
                            about = (getattr(fc, "about", "") or "")[:200]
                        except FloodWaitError:
                            raise
                        except Exception:
                            participants = int(getattr(ent, "participants_count", 0) or 0)
                            about = ""
                        title = getattr(ent, "title", "") or ""
                        uname = getattr(ent, "username", "") or name
                        if getattr(ent, "forum", False):
                            ckind = "forum"
                        elif getattr(ent, "broadcast", False):
                            ckind = "broadcast"
                        elif getattr(ent, "megagroup", False):
                            ckind = "supergroup"
                        else:
                            ckind = "channel"
                        cid = f"-100{ent.id}"
                        if uname and uname.lower() != name:
                            # 别名：以实际用户名为准，旧名保留到 alias
                            pass
                        rec.update({
                            "status": "ok",
                            "cid": cid,
                            "title": title,
                            "username": uname,
                            "alias": name if uname.lower() != name else "",
                            "kind": ckind,
                            "participants": participants,
                            "about": about,
                            "source": "link",
                        })
                        resolved += 1
                    elif kind == "User":
                        if not getattr(ent, "bot", False):
                            rec.update({"status": "skip", "error": "user"})
                            break
                        rec.update({
                            "status": "ok",
                            "cid": f"bot{ent.id}",
                            "title": getattr(ent, "first_name", "") or name,
                            "username": getattr(ent, "username", "") or name,
                            "alias": name,
                            "kind": "bot",
                            "participants": 0,
                            "about": (getattr(ent, "about", "") or "")[:200] if hasattr(ent, "about") else "",
                            "source": "link",
                        })
                        resolved += 1
                    else:
                        rec.update({"status": "skip", "error": kind})
                    break
                except FloodWaitError as e:
                    wait = int(getattr(e, "seconds", 30)) + 1
                    # 实测一次性解析 ~170 个用户名后会被 Telegram 罚等 9 小时
                    # （FloodWait 33197s）。罚等超过阈值就直接收工落盘，
                    # 已解析的结果保留，下次运行自动跳过 status=ok 的条目。
                    if wait > args.max_flood_wait:
                        print(
                            f"  FloodWait {wait}s 超过上限 {args.max_flood_wait}s，"
                            f"先落盘 {resolved} 个结果后退出（下次运行会断点续跑）",
                            flush=True,
                        )
                        return
                    print(f"  FloodWait {wait}s ...", flush=True)
                    await asyncio.sleep(wait)
                except Exception as e:
                    rec["error"] = f"{type(e).__name__}: {str(e)[:80]}"
                    break
            results[name] = rec
            done += 1
            if args.delay:
                await asyncio.sleep(args.delay)
            if done % 25 == 0:
                ok = sum(1 for r in results.values() if r.get("status") == "ok")
                print(f"[{done}/{len(cands)}] ok={ok} elapsed={time.time()-t0:.0f}s", flush=True)
                _write(out_path, results)
    finally:
        _write(out_path, results)
        await client.disconnect()
        shutil.rmtree(sess.parent, ignore_errors=True)
    print(f"完成：解析 {resolved} 个，总目录 {sum(1 for r in results.values() if r.get('status')=='ok')} 个，"
          f"耗时 {time.time()-t0:.0f}s", flush=True)


def _write(path: Path, results: dict[str, dict]):
    rows = [r for r in results.values() if r.get("status") == "ok"]
    rows.sort(key=lambda r: (-(r.get("participants") or 0), r.get("username", "")))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(description="从 t.me 链接解析公开频道目录（不 join、不读消息）")
    ap.add_argument("--db", default="~/tgs/tgsearch.db")
    ap.add_argument("--out", default="~/tgs/directory.json")
    ap.add_argument("--proxy", default=os.environ.get("TGSEARCH_TG_PROXY", ""))
    ap.add_argument("--limit", type=int, default=400, help="最多解析多少个候选用户名（按链接出现次数降序）")
    ap.add_argument("--min-links", type=int, default=1)
    ap.add_argument("--delay", type=float, default=0.15)
    ap.add_argument("--max-flood-wait", type=float, default=120.0,
                    help="FloodWait 超过该秒数就停止并落盘（默认 120s），避免被罚等数小时")
    a = ap.parse_args()

    db = Path(a.db).expanduser()
    out = Path(a.out).expanduser()
    if not db.is_file():
        raise SystemExit(f"找不到数据库：{db}")

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    known = {r[0].lower(): {"cid": r[0]} for r in conn.execute(
        "SELECT username FROM channels WHERE username <> ''")}
    # 已有目录：保留历史解析结果，重跑只补新增
    prev: dict[str, dict] = {}
    if out.is_file():
        for r in json.loads(out.read_text(encoding="utf-8")):
            if r.get("username"):
                prev[r["username"].lower()] = r
    counts: Counter[str] = Counter()
    for (text,) in conn.execute("SELECT text FROM messages WHERE text LIKE '%t.me/%'"):
        for m in LINK_RE.findall(text or ""):
            counts[m.lower()] += 1
    cands = [
        (name, n) for name, n in counts.most_common()
        if name not in known and name not in SYSTEM_NAMES and n >= a.min_links
    ][: a.limit]
    print(f"候选 {len(cands)} 个（链接里共 {len(counts)} 个唯一用户名，已收录 {len(known)} 已加入频道，"
          f"历史目录 {len(prev)}）", flush=True)
    known_dir = {k: v for k, v in prev.items() if v.get("status") == "ok"}
    asyncio.run(resolve_all(a, cands, known_dir, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
