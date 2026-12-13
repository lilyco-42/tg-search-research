#!/usr/bin/env python3
"""SurrealDB 全量召回 + 真实延迟（常驻服务 + HTTP 持久连接，用 urllib）。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8000"
AUTH = "Basic " + __import__("base64").b64encode(b"root:root").decode()
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def sql(stmt):
    req = urllib.request.Request(
        BASE + "/sql",
        data=stmt.encode(),
        headers={"Authorization": AUTH,
                 "Content-Type": "text/plain",
                 "Accept": "application/json",
                 "surreal-ns": "t", "surreal-db": "t"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        return json.loads(r.read().decode())


docs = []
for line in open("/tmp/messages.jsonl", encoding="utf-8"):
    m = json.loads(line)
    docs.append((len(docs) + 1, (m.get("text") or ""),
                 (m.get("file_name") or "")))
truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, t, f in docs
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

print("=== 基线延迟 ===")
ts = []
for _ in range(10):
    t = time.perf_counter()
    sql("RETURN 1;")
    ts.append((time.perf_counter() - t) * 1000)
ts.sort()
print("  SELECT 1  p50=%.2fms" % ts[len(ts) // 2])

print("\n=== 召回 + 延迟 ===")
rec = []
for q in QUERIES:
    stmt = 'SELECT n FROM msg WHERE body @@ "%s" OR fname @@ "%s";' % (q, q)
    ts = []
    res = None
    for _ in range(3):
        t = time.perf_counter()
        res = sql(stmt)
        ts.append((time.perf_counter() - t) * 1000)
    ids = set()
    try:
        for row in (res[0].get("result") or []):
            if isinstance(row, dict) and "n" in row:
                ids.add(int(row["n"]))
    except Exception:
        pass
    gs = truth[q]
    if not gs:
        continue
    inter = len(gs & ids)
    rec.append(inter / len(gs))
    ts.sort()
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  p50=%7.1fms"
          % (q, len(gs), len(ids), inter / len(gs) * 100, ts[len(ts) // 2]))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== 相关度排序 top-5 ===")
for q in ["游戏", "更新", "破解", "apk", "游"]:
    stmt = ('SELECT n, search::score(1) AS s FROM msg '
            'WHERE body @@ "%s" ORDER BY s DESC LIMIT 5;' % q)
    ts = []
    for _ in range(5):
        t = time.perf_counter()
        sql(stmt)
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    print("  [%-8s] p50=%7.1fms" % (q, ts[len(ts) // 2]))
