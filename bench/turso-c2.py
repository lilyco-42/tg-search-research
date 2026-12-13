#!/usr/bin/env python3
"""Turso 0.8.4 对照（修正引号转义，确保 15191 条一条不丢）。

上一版丢 38 条的原因：语料里有未闭合的单引号和换行，
我用 '' 转义不够，需要把内容整体包进 hex() 或改用参数绑定。
方案：正文走 X'hex' 字面量，彻底绕开引号/换行/反斜杠。
"""
import json
import os
import subprocess
import time

TURSO = "/home/radxa/bench/bin/tursodb"
DB = "/home/radxa/bench/turso-c2.db"
CORPUS = "/home/radxa/bench/messages.jsonl"
LOADFILE = "/home/radxa/bench/turso_load2.sql"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]

EXP = "--experimental-index-method"


def sql(q, db=DB, timeout=3600, via_file=None):
    args = [TURSO, EXP, "-m", "list", db]
    inp = (".read %s\n" % via_file) if via_file else q
    p = subprocess.run(args, input=inp, text=True,
                       capture_output=True, timeout=timeout)
    return p.stdout, p.stderr


for f in (DB, DB + "-wal", DB + "-shm"):
    if os.path.exists(f):
        os.remove(f)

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

sql("CREATE TABLE msg (id INTEGER PRIMARY KEY, ch TEXT, all_t TEXT);")
out, err = sql("CREATE INDEX fts_all ON msg USING fts (all_t) "
               "WITH (tokenizer='ngram', min_gram=1, max_gram=2);")
print("索引:", (out + err).strip()[:120] or "ok")

print("=== 导入（正文用 X'hex' 字面量，零转义风险）===")
t0 = time.time()
with open(LOADFILE, "w", encoding="utf-8") as f:
    f.write("BEGIN;\n")
    for did, text, fname, ch in docs:
        blob = (text + " " + fname).encode("utf-8")
        f.write("INSERT INTO msg VALUES (%d, '%s', CAST(X'%s' AS TEXT));\n"
                % (did, ch.replace("'", "''"), blob.hex()))
    f.write("COMMIT;\n")
out, err = sql("", via_file=LOADFILE, timeout=3600)
dt = time.time() - t0
print("  导入 %.1fs  err=%s" % (dt, (out + err).strip()[:200] or "无"))

o, _ = sql("SELECT count(*) FROM msg;")
nums = [l.strip() for l in o.strip().splitlines() if l.strip().isdigit()]
print("  行数:", nums[-1] if nums else "?", "（应为 %d）" % len(docs))

size = sum(os.path.getsize(f) for f in (DB, DB + "-wal") if os.path.exists(f))
print("  库体积 %.1f MiB  (%.0f B/条)" % (size / 2**20, size / len(docs)))

print("\n=== 召回（ngram 1-2）===")
rec, lat = [], []
for q in QUERIES:
    qq = q.replace("'", "''")
    t0 = time.perf_counter()
    o, e = sql("SELECT count(*) FROM msg WHERE fts_match(all_t, '%s');" % qq)
    dt = (time.perf_counter() - t0) * 1000
    ns = [l.strip() for l in o.strip().splitlines() if l.strip().isdigit()]
    if not ns:
        print("  [%-8s] 失败 %s" % (q, (o + e).strip()[:80]))
        continue
    n = int(ns[-1])
    gs = truth[q]
    r = min(n, len(gs)) / len(gs) if gs else 0
    rec.append(r)
    lat.append(dt)
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %6.1fms%s"
          % (q, len(gs), n, r * 100, dt, "" if r >= 0.995 else "  ← 漏"))

print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))
lat.sort()
print("  → 延迟 p50 %.1fms p95 %.1fms（含 CLI 启动 ~80ms 固定开销）"
      % (lat[len(lat) // 2], lat[int(len(lat) * 0.95)]))

# 排序与高亮能力（功能面对照）
print("\n=== 功能面（Tantivy 需自己写的部分）===")
o, e = sql("SELECT id, fts_score(all_t, '游戏') AS s FROM msg "
           "WHERE fts_match(all_t, '游戏') ORDER BY s DESC LIMIT 3;")
print("  fts_score:", " | ".join(l for l in o.strip().splitlines()[:4]) or e[:100])
o, e = sql("SELECT fts_highlight(all_t, '<b>', '</b>', '游戏') AS h FROM msg "
           "WHERE fts_match(all_t, '游戏') LIMIT 1;")
print("  fts_highlight:", (o.strip().splitlines() or ["?"])[0][:90])
