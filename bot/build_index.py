"""把 tgmirror 的 SQLite 元数据索引搬进 Tantivy。

用法：
    python3 build_index.py                  # 增量（只补新消息）
    python3 build_index.py --rebuild        # 全量重建
    python3 build_index.py --stats          # 只看状态

数据源：~/.local/share/tgmirror/index/<channel_id>.db
输出：  ~/.local/share/tgmirror/index/<channel_id>.tantivy/

为什么不在 SQLite 里直接建 FTS5：
  FTS5 的 trigram 最小 3 字符，中文两字词（游戏/更新/破解）命中 0；
  bigram 方案 ORDER BY bm25 在 30 万条要 100-164ms。Tantivy 是 2ms。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from search_core import SearchIndex

DATA_DIR = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
INDEX_DIR = DATA_DIR / "index"


def channels() -> list[tuple[str, Path]]:
    out = []
    for p in sorted(INDEX_DIR.glob("*.db")):
        cid = p.name.removesuffix(".db")
        if cid.lstrip("-").isdigit():
            out.append((cid, p))
    return out


def channel_title(conn: sqlite3.Connection, cid: str) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key IN "
            "('title','channel_title','name') LIMIT 1").fetchone()
        if row and row[0]:
            return row[0]
    except sqlite3.Error:
        pass
    return cid


def rows_of(db: Path):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for (raw,) in conn.execute("SELECT data FROM messages ORDER BY id"):
            try:
                yield json.loads(raw)
            except ValueError:
                continue
    finally:
        conn.close()


def build_one(cid: str, db: Path, rebuild: bool) -> dict:
    dest = INDEX_DIR / f"{cid}.tantivy"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    title = channel_title(conn, cid)
    total = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    conn.close()

    if rebuild and dest.exists():
        shutil.rmtree(dest)

    exists = dest.is_dir() and any(dest.iterdir())
    if exists and not rebuild:
        old = SearchIndex.open(dest)
        have = old.count()
        if have >= total:
            print(f"  {cid} 跳过（已有 {have:,} / {total:,}）")
            return {"cid": cid, "added": 0, "total": have, "skipped": True}
        print(f"  {cid} 增量：有 {have:,}，要 {total:,} → 全量重建更省事")
        shutil.rmtree(dest)

    t0 = time.time()
    ix = SearchIndex.open(dest, create=True)
    n = 0
    with ix.writer(heap_mb=64) as w:
        for d in rows_of(db):
            w.add(doc_id=d["id"], channel=cid,
                  body=(d.get("text") or ""),
                  fname=(d.get("file_name") or ""))
            n += 1
    dt = time.time() - t0
    size = sum(f.stat().st_size for f in dest.rglob("*") if f.is_file())
    print(f"  {cid} [{title}] {n:,} 条  {dt:.1f}s  {size / 2**20:.1f} MiB")
    return {"cid": cid, "added": n, "total": n, "size": size, "secs": dt}


def stats() -> None:
    rows = channels()
    if not rows:
        print("没有找到任何 SQLite 索引，先跑 tgmirror collect")
        return
    print(f"{'频道':<22} {'消息':>8} {'SQLite':>9} {'Tantivy':>9}  标题")
    print("-" * 76)
    tot_m = tot_s = tot_t = 0
    for cid, db in rows:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        title = channel_title(conn, cid)
        n = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        conn.close()
        s_sz = db.stat().st_size
        d = INDEX_DIR / f"{cid}.tantivy"
        t_sz = sum(f.stat().st_size for f in d.rglob("*")
                   if f.is_file()) if d.is_dir() else 0
        tot_m += n
        tot_s += s_sz
        tot_t += t_sz
        print(f"{cid:<22} {n:>8,} {s_sz/2**20:>8.1f}M {t_sz/2**20:>8.1f}M  {title[:30]}")
    print("-" * 76)
    print(f"{'合计':<22} {tot_m:>8,} {tot_s/2**20:>8.1f}M {tot_t/2**20:>8.1f}M")


def main() -> int:
    ap = argparse.ArgumentParser(description="构建 Tantivy 搜索索引")
    ap.add_argument("--rebuild", action="store_true", help="全量重建")
    ap.add_argument("--stats", action="store_true", help="只看状态")
    ap.add_argument("--only", help="只处理某个频道 id")
    args = ap.parse_args()

    if args.stats:
        stats()
        return 0

    rows = channels()
    if args.only:
        rows = [r for r in rows if r[0] == args.only]
    if not rows:
        print("没有可索引的频道", file=sys.stderr)
        return 1

    print(f"目标 {len(rows)} 个频道 → {INDEX_DIR}")
    t0 = time.time()
    grand = 0
    for cid, db in rows:
        r = build_one(cid, db, args.rebuild)
        grand += r.get("added", 0)
    print(f"\n完成：{grand:,} 条，{time.time() - t0:.1f}s")
    stats()
    return 0


if __name__ == "__main__":
    sys.exit(main())
