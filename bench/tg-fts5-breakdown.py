#!/usr/bin/env python3
"""定位 FTS5 慢在哪：排序(bm25) vs 匹配本身。"""
import re
import sqlite3
import time

CJK = r"\u4e00-\u9fff"


def bigram(s: str) -> str:
    out = []
    for run in re.findall(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+", s.strip()):
        if re.fullmatch(rf"[{CJK}]+", run):
            out += [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        else:
            out.append(run.lower())
    return " ".join(out)


con = sqlite3.connect("/tmp/fts-300k.db")
con.execute("PRAGMA cache_size=-64000")

VARIANTS = [
    ("无排序 LIMIT5", "SELECT m.ch,m.msg_id FROM fts JOIN msg m ON m.rowid=fts.rowid "
                   "WHERE fts MATCH ? LIMIT 5"),
    ("bm25 排序 LIMIT5", "SELECT m.ch,m.msg_id,bm25(fts,1.0,0.6) AS r FROM fts "
                     "JOIN msg m ON m.rowid=fts.rowid WHERE fts MATCH ? ORDER BY r LIMIT 5"),
    ("仅 count", "SELECT count(*) FROM fts WHERE fts MATCH ?"),
]

for kw in ["游戏", "apk", "刀剑神域"]:
    q = " ".join('"{}"'.format(t) for t in bigram(kw).split())
    print("[{}]".format(kw))
    for name, sql in VARIANTS:
        ts = []
        for _ in range(3):
            t = time.perf_counter()
            con.execute(sql, (q,)).fetchall()
            ts.append((time.perf_counter() - t) * 1000)
        ts.sort()
        print("  {:18} {:8.2f} ms".format(name, ts[len(ts) // 2]))
