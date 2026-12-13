#!/usr/bin/env python3
"""PostgreSQL pg_trgm 真实延迟：持久连接 + EXPLAIN ANALYZE 服务器端时间。"""
import time

import psycopg2

QUERIES = ["游戏", "更新", "破解", "芒果", "刀剑神域", "apk", "mod", "ai", "游"]

c = psycopg2.connect(host="127.0.0.1", user="bench", password="bench",
                     dbname="tgtest")
c.autocommit = True
cur = c.cursor()


def timed(sql, args=None, n=10):
    ts = []
    for _ in range(n):
        t = time.perf_counter()
        cur.execute(sql, args)
        rows = cur.fetchall()
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    return ts[len(ts) // 2], ts[int(len(ts) * 0.95)], len(rows)


print("=== 基线 ===")
p50, p95, _ = timed("SELECT 1")
print("  SELECT 1            p50=%.3fms" % p50)
p50, p95, _ = timed("SELECT body FROM msg WHERE id=%s", (100,))
print("  主键点查             p50=%.3fms" % p50)

print("=== pg_trgm ILIKE 命中数 ===")
for kw in QUERIES:
    p50, p95, n = timed(
        "SELECT id FROM msg WHERE (body || ' ' || file_name) LIKE %s",
        ("%" + kw + "%",), n=5)
    print("  [%-8s] n=%-6d p50=%7.2fms p95=%7.2fms" % (kw, n, p50, p95))

print("=== pg_trgm ILIKE top-5（带 ORDER BY 相关度近似）===")
for kw in QUERIES:
    p50, p95, n = timed(
        "SELECT id, similarity(body || ' ' || file_name, %s) AS s "
        "FROM msg WHERE (body || ' ' || file_name) LIKE %s "
        "ORDER BY s DESC LIMIT 5",
        (kw, "%" + kw + "%"), n=5)
    print("  [%-8s] p50=%7.2fms p95=%7.2fms" % (kw, p50, p95))

print("=== 对照：原生 tsvector（无中文分词器）===")
for kw in ["游戏", "apk"]:
    try:
        cur.execute("SELECT count(*) FROM msg WHERE to_tsvector('simple', "
                    "body || ' ' || file_name) @@ plainto_tsquery('simple', %s)",
                    (kw,))
        print("  [%-8s] tsvector 命中 = %d" % (kw, cur.fetchone()[0]))
    except Exception as e:
        print("  [%s] %s" % (kw, str(e)[:80]))

c.close()
