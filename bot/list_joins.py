"""枚举账号已加入的全部频道/群，输出可批量建索引的清单。

只读：拿一份 session 副本连上去，`iter_dialogs` 列举，然后立刻断开。
不加入任何新群、不发消息、不下载，只读公开的对话元数据。

用法：
    python3 list_joins.py              # 只列清单
    python3 list_joins.py --json out.json
    python3 list_joins.py --importable  # 额外标出「有用户名、可直接 inspect」的
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def _cred(name: str) -> str:
    """tgmirror 既支持直接值也支持 *_FILE，这里统一读出来。"""
    v = os.environ.get(f"TGMIRROR_{name.upper()}")
    if v:
        return v.strip()
    f = os.environ.get(f"TGMIRROR_{name.upper()}_FILE")
    candidates = []
    if f:
        candidates.append(Path(f))
    candidates.append(Path(f"~/.config/tgmirror/{name}").expanduser())
    for p in candidates:
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            continue
    return ""


def _session_copy() -> Path:
    """复制 session 到临时文件。绝不动原文件，也不用它并发连。"""
    src = Path("~/.local/share/tgmirror/sessions/default.session").expanduser()
    if not src.is_file():
        raise SystemExit(f"找不到 session：{src}")
    tmp = Path(tempfile.mkdtemp(prefix="tglist-")) / "ro.session"
    shutil.copyfile(src, tmp)
    return tmp


async def _collect(session: Path) -> list[dict]:
    from telethon import TelegramClient

    api_id = _cred("api_id")
    api_hash = _cred("api_hash")
    if not api_id.isdigit() or not api_hash:
        raise SystemExit("缺少 api_id/api_hash（见 ~/.config/tgmirror/）")

    out: list[dict] = []
    client = TelegramClient(str(session), int(api_id), api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("session 未授权")
        me = await client.get_me()
        print(f"账号：{me.first_name or ''} @{me.username or '-'} (id={me.id})",
              file=sys.stderr)
        async for d in client.iter_dialogs():
            ent = d.entity
            kind = type(ent).__name__
            # 只要频道 / 超级群 / 普通群；跳过私聊和 bot
            if kind not in ("Channel", "Chat"):
                continue
            out.append({
                "id": getattr(ent, "id", None),
                "title": d.name or "",
                "username": getattr(ent, "username", None) or "",
                "kind": ("forum" if getattr(ent, "forum", False)
                         else "broadcast" if getattr(ent, "broadcast", False)
                         else "supergroup" if kind == "Channel"
                         else "group"),
                "noforwards": bool(getattr(ent, "noforwards", False)),
                "megagroup": bool(getattr(ent, "megagroup", False)),
                "participants": getattr(ent, "participants_count", None),
                "unread": d.unread_count,
            })
    finally:
        await client.disconnect()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="列出账号已加入的频道/群")
    ap.add_argument("--json", help="写入 JSON 文件")
    ap.add_argument("--importable", action="store_true",
                    help="只列有 username 的（可直接 inspect 的）")
    a = ap.parse_args()

    session = _session_copy()
    try:
        rows = asyncio.run(_collect(session))
    finally:
        shutil.rmtree(session.parent, ignore_errors=True)

    if a.importable:
        rows = [r for r in rows if r["username"]]

    rows.sort(key=lambda r: -(r["participants"] or 0))
    print(f"\n共 {len(rows)} 个频道/群\n")
    print(f"{'标题':<30}{'用户名':<22}{'类型':<11}{'成员':>8}")
    print("-" * 74)
    for r in rows:
        print(f"{r['title'][:28]:<30}"
              f"{('@' + r['username']) if r['username'] else '-':<22}"
              f"{r['kind']:<11}{(r['participants'] or 0):>8,}")

    if a.json:
        Path(a.json).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n写入 {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
