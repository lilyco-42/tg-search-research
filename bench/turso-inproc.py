#!/usr/bin/env python3
"""Turso 进程内真实延迟（用 pyturso 绑定，消除 CLI 启动开销）。

这是与 Tantivy 的**公平对照**：
  Tantivy  : import tantivy，进程内 search()
  Turso    : import turso，进程内 cursor.execute()

数据库复用 turso-c2.db（已导入 15191 条 + ngram(1,2) 索引）。
"""
import json
import os
import statistics
import time

import turso

DB = "/home/radxa/bench/turso-c2.db"
CORPUS = "/home/radxa/bench/messages.jsonl"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]

docs = []
for line in open(CORPUS, encoding="utf-8"):
    m = json.loads(line)
    docs.append((len(docs) + 1, (m.get("text") or ""),
                 (m.get("file_name") or ""), (m.get("ch") or "")))
truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, t, f, c in docs
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

con = turso.connect(DB)
print("连接:", DB)


def one(q, limit=5):
    cur = con.execute(
        "SELECT id FROM msg WHERE fts_match(all_t, ?) LIMIT ?", (q, limit))
    return cur.fetchall()


print("\n=== 预热 ===")
for q in QUERIES[:3]:
    one(q)
print("  done")

print("\n=== 召回 + 延迟（进程内，每词 30 次）===")
rec, lat = [], []
for q in QUERIES:
    rows = one(q, limit=100000)
    got = {r[0] for r in rows}
    gs = truth[q]
    r = len(gs & got) / len(gs) if gs else 0
    rec.append(r)
    ts = []
    for _ in range(30):
        t0 = time.perf_counter()
        one(q, limit=5)
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    lat.append((ts[len(ts) // 2], ts[int(len(ts) * 0.95)]))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  p50=%6.2fms p95=%6.2fms"
          % (q, len(gs), len(got), r * 100, ts[len(ts) // 2],
             ts[int(len(ts) * 0.95)]))

p50 = statistics.median([x[0] for x in lat])
p95 = statistics.median([x[1] for x in lat])
print("\n  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))
print("  → 全查询 p50 中位数 %.2fms，p95 中位数 %.2fms" % (p50, p95))
print("  → 最大延迟 %.2fms" % max(x[1] for x in lat))

# 功能面
print("\n=== 功能面 ===")
cur = con.execute("SELECT id, fts_score(all_t, '游戏') AS s FROM msg "
                  "WHERE fts_match(all_t, '游戏') ORDER BY s DESC LIMIT 3")
print("  fts_score 排序:", cur.fetchall())
cur = con.execute("SELECT fts_highlight(all_t, '<b>', '</b>', '游戏') FROM msg "
                  "WHERE fts_match(all_t, '游戏') LIMIT 1")
print("  fts_highlight:", str(cur.fetchall())[:110])
cur = con.execute("SELECT count(*) FROM msg WHERE fts_match(all_t, '游戏') "
                  "AND ch IS NOT NULL")
print("  组合筛选:", cur.fetchall())

# 体积
size = sum(os.path.getsize(f) for f in (DB, DB + "-wal") if os.path.exists(f))
print("\n  库体积 %.1f MiB (%.0f B/条)" % (size / 2**20, size / len(docs)))
