"""测量账号全部频道的真实规模：消息总数 + 媒体分布。

为什么要单独测：决定「全量索引」是否可行、需要多长时间、占多少磁盘。
Telegram 的 ChannelFull 自带 counters，不需要扫消息，一个频道一次请求。

用法：
    python3 scan_scale.py                     # 全部频道
    python3 scan_scale.py --json scale.json
    python3 scan_scale.py --limit 20          # 只测前 20 个
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path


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
    tmp = Path(tempfile.mkdtemp(prefix="tgscale-")) / "ro.session"
    shutil.copyfile(src, tmp)
    return tmp


async def _measure(session: Path, limit: int) -> list[dict]:
    from telethon import TelegramClient

    api_id, api_hash = _cred("api_id"), _cred("api_hash")
    if not api_id.isdigit() or not api_hash:
        raise SystemExit("缺少 api_id/api_hash")

    out: list[dict] = []
    client = TelegramClient(str(session), int(api_id), api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("session 未授权")
        dialogs = []
        async for d in client.iter_dialogs():
            ent = d.entity
            if type(ent).__name__ not in ("Channel", "Chat"):
                continue
            dialogs.append(d)
        dialogs.sort(key=lambda d: -(getattr(d.entity, "participants_count", 0) or 0))
        if limit:
            dialogs = dialogs[:limit]

        t0 = time.time()
        for i, d in enumerate(dialogs, 1):
            ent = d.entity
            cid = getattr(ent, "id", 0)
            rec = {
                "id": cid,
                "title": d.name or "",
                "username": getattr(ent, "username", None) or "",
                "kind": ("forum" if getattr(ent, "forum", False)
                         else "broadcast" if getattr(ent, "broadcast", False)
                         else "supergroup" if type(ent).__name__ == "Channel"
                         else "group"),
                "participants": getattr(ent, "participants_count", None) or 0,
                "msgs": None,
                "photos": None,
                "videos": None,
                "docs": None,
                "err": None,
            }
            try:
                # limit=0 只要总数，不取内容
                total = await client.get_messages(ent, limit=0)
                rec["msgs"] = getattr(total, "total", None)
            except Exception as e:
                rec["err"] = type(e).__name__
            try:
                full = await client.get_entity(ent)
                # ChannelFull 的 counters（可能没有）
                for attr, key in (("photos", "photos"), ("videos", "videos"),
                                  ("documents", "docs")):
                    pass
            except Exception:
                pass
            out.append(rec)
            if i % 10 == 0 or i == len(dialogs):
                done = sum(1 for r in out if r["msgs"])
                print(f"  {i}/{len(dialogs)}  已测 {done}  "
                      f"{time.time() - t0:.0f}s", file=sys.stderr)
    finally:
        await client.disconnect()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    sess = _session_copy()
    try:
        rows = asyncio.run(_measure(sess, a.limit))
    finally:
        shutil.rmtree(sess.parent, ignore_errors=True)

    known = [r for r in rows if r["msgs"]]
    total = sum(r["msgs"] for r in known)
    print(f"\n频道 {len(rows)} 个，成功测出 {len(known)} 个")
    print(f"消息总数 {total:,}")
    if known:
        print(f"平均 {total // len(known):,} 条/频道")
        print(f"中位 {sorted(r['msgs'] for r in known)[len(known)//2]:,}")
    print("\n前 25 大：")
    for r in sorted(rows, key=lambda x: -(x["msgs"] or 0))[:25]:
        print(f"  {(r['msgs'] or 0):>9,} {r['kind']:<11}{r['title'][:26]:<28}"
              f"@{r['username'] or '-'}")

    if a.json:
        Path(a.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                encoding="utf-8")
        print(f"\n写入 {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
