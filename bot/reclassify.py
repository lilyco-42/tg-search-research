"""重算已采集数据的分类与标签（不重新连 Telegram）。

为什么需要：分类规则会随语料变化调整（例如发现「图片消息其实在发游戏」，
把内容语义提到载体类型之前）。重跑采集要 1 小时且要连网，而分类是纯本地
计算——一条 UPDATE 就够。

用法：
    python3 reclassify.py                      # 重算分类
    python3 reclassify.py --tags               # 同时重算标签
    python3 reclassify.py --db ~/tgdata/tgsearch.db
"""

from __future__ import annotations

import argparse
import importlib.util
import sqlite3
import sys
import time
from pathlib import Path


def _load_collect():
    spec = importlib.util.spec_from_file_location(
        "collect", Path(__file__).with_name("collect.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="~/tgdata/tgsearch.db")
    ap.add_argument("--tags", action="store_true", help="同时重算标签")
    a = ap.parse_args()

    mod = _load_collect()
    conn = sqlite3.connect(str(Path(a.db).expanduser()))
    titles = dict(conn.execute("SELECT cid, title FROM channels"))

    t0 = time.time()
    changed = 0
    rows = conn.execute(
        "SELECT channel, id, text, file_name, mime_class, category FROM messages"
    ).fetchall()
    print(f"扫描 {len(rows):,} 条…")

    upd = []
    for cid, mid, text, fname, mcls, old_cat in rows:
        new_cat = mod.classify(text or "", fname or "", mcls or "other",
                               titles.get(cid, ""))
        if new_cat != old_cat:
            upd.append((new_cat, cid, mid))
            changed += 1
    conn.executemany(
        "UPDATE messages SET category=? WHERE channel=? AND id=?", upd)
    conn.commit()
    print(f"分类变更 {changed:,} 条  ({(time.time()-t0):.1f}s)")

    if a.tags:
        t1 = time.time()
        tag_rows = []
        for cid, mid, text, fname, mcls in conn.execute(
            "SELECT channel, id, text, file_name, mime_class FROM messages"
        ):
            tags = mod.build_tags(text or "", fname or "", mcls or "other", [])
            for t in tags:
                tag_rows.append((cid, mid, t))
        conn.execute("DELETE FROM tags")
        conn.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", tag_rows)
        conn.commit()
        print(f"标签重建 {len(tag_rows):,} 条  ({(time.time()-t1):.1f}s)")

    print("\n=== 新分布 ===")
    for r in conn.execute(
            "SELECT category, count(*) FROM messages GROUP BY category "
            "ORDER BY 2 DESC"):
        print(f"  {r[0]:<14} {r[1]:>8,}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
