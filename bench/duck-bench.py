#!/usr/bin/env python3
"""DuckDB 全文检索能力实测。

DuckDB 没有内建全文索引（无 FTS5、无倒排），只能：
  1) LIKE '%x%' 全表扫
  2) FTS extension（实验性，基于 Tantivy 移植）
本脚本测两者。
"""
import json
import time

import duckdb

QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]

docs = []
for line in open("/home/radxa/bench/messages.jsonl", encoding="utf-8"):
    m = json.loads(line)
    docs.append((len(docs) + 1, (m.get("text") or ""),
                 (m.get("file_name") or ""), (m.get("ch") or "")))
truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, t, f, c in docs
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

con = duckdb.connect("/home/radxa/bench/duck.db")
con.execute("DROP TABLE IF EXISTS msg")
con.execute("""CREATE TABLE msg (id INT, ch VARCHAR, body VARCHAR,
               fname VARCHAR, txt AS (body || ' ' || fname))""")
t0 = time.time()
con.executemany("INSERT INTO msg (id, ch, body, fname) VALUES (?,?,?,?)",
                [(i, c, b, f) for i, b, f, c in docs])
print("导入 %.1fs" % (time.time() - t0))

print("\n=== 方案 A：LIKE 全表扫（无索引，无排序）===")
rec = []
for q in QUERIES:
    t0 = time.perf_counter()
    n = con.execute("SELECT COUNT(*) FROM msg WHERE txt ILIKE ?",
                    ["%" + q + "%"]).fetchone()[0]
    dt = (time.perf_counter() - t0) * 1000
    gs = truth[q]
    if not gs:
        continue
    rec.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %6.1f ms"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100, dt))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== 方案 B：FTS 扩展（若可用） ===")
try:
    con.execute("INSTALL fts; LOAD fts;")
    con.execute("""PRAGMA create_fts_index('msg', 'id', 'body', 'fname',
                  stemmer='none', stopwords='none')""")
    print("  FTS 索引创建成功")
    rec2 = []
    for q in QUERIES:
        try:
            t0 = time.perf_counter()
            n = con.execute(
                "SELECT COUNT(*) FROM (SELECT *, fts_main_msg.match_bm25(id, ?) AS s "
                "FROM msg) WHERE s IS NOT NULL", [q]).fetchone()[0]
            dt = (time.perf_counter() - t0) * 1000
            gs = truth[q]
            if not gs:
                continue
            rec2.append(min(n, len(gs)) / len(gs))
            print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %6.1f ms"
                  % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100, dt))
        except Exception as e:
            print("  [%s] %s" % (q, str(e)[:100]))
    if rec2:
        print("  → 平均召回 %.2f%%" % (sum(rec2) / len(rec2) * 100))
except Exception as e:
    print("  FTS 不可用:", str(e)[:200])
