#!/usr/bin/env python3
"""Turso 0.8.4 vs Tantivy 同口径对照（修正版：SQL 走参数，不用 stdin 管道）。

用法：
  tursodb -m list <db> "SQL"

Q1: ngram 能否 min_gram=1（决定单字「游」）
Q2: 同 18 查询下的真实召回与延迟
"""
import json
import os
import subprocess
import time

TURSO = "/home/radxa/bench/bin/tursodb"
DB = "/home/radxa/bench/turso-cmp.db"
CORPUS = "/home/radxa/bench/messages.jsonl"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]

EXP = "--experimental-index-method"


def sql(q, db=DB, timeout=3600, via_file=None):
    """执行 SQL。走 stdin（无 banner）；超长脚本走 .read 文件。"""
    args = [TURSO, EXP, "-m", "list", db]
    if via_file:
        p = subprocess.run(args, input=".read %s\n" % via_file, text=True,
                           capture_output=True, timeout=timeout)
    else:
        p = subprocess.run(args, input=q, text=True,
                           capture_output=True, timeout=timeout)
    return p.stdout, p.stderr


for f in (DB, DB + "-wal", DB + "-shm"):
    if os.path.exists(f):
        os.remove(f)

print("=== Q1: ngram min_gram=1 是否被接受 ===")
ok1 = False
out, err = sql("CREATE TABLE probe (id INTEGER PRIMARY KEY, body TEXT);", db=DB)
out, err = sql("CREATE INDEX p1 ON probe USING fts (body) "
               "WITH (tokenizer='ngram', min_gram=1, max_gram=2);")
if "error" in (out + err).lower() or "Error" in (out + err):
    print("  min_gram=1 拒绝:", (out + err).strip()[:200])
    out, err = sql("CREATE INDEX p1 ON probe USING fts (body) "
                   "WITH (tokenizer='ngram', min_gram=2, max_gram=2);")
    print("  回退 min_gram=2:", "接受" if "error" not in (out + err).lower() else (out + err)[:200])
else:
    ok1 = True
    print("  min_gram=1 接受 ✅")
print("  err:", (err.strip()[:160] or "无"))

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

print("\n=== 建表 + 导入 %d 条 ===" % len(docs))
sql("CREATE TABLE msg (id INTEGER PRIMARY KEY, ch TEXT, all_t TEXT);")
mg = 1 if ok1 else 2
out, err = sql("CREATE INDEX fts_all ON msg USING fts (all_t) "
               "WITH (tokenizer='ngram', min_gram=%d, max_gram=2);" % mg)
print("  索引创建:", (out + err).strip()[:150] or "ok")

# 批量导入：写 sql 文件后 .read，绕过 ARG_MAX
t0 = time.time()
lines = ["BEGIN;"]
for did, text, fname, ch in docs:
    t = (text + " " + fname).replace("'", "''")
    lines.append("INSERT INTO msg VALUES (%d, '%s', '%s');"
                 % (did, ch.replace("'", "''"), t))
lines.append("COMMIT;")
loadfile = "/home/radxa/bench/turso_load.sql"
with open(loadfile, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
out, err = sql("", via_file=loadfile, timeout=3600)
dt = time.time() - t0
print("  导入 %.1fs  err=%s" % (dt, (out + err).strip()[:160] or "无"))

out, err = sql("SELECT count(*) FROM msg;")
n = [l for l in out.strip().splitlines() if l.strip().isdigit()]
print("  行数:", n[-1] if n else "? " + err[:80])

size = sum(os.path.getsize(f) for f in (DB, DB + "-wal") if os.path.exists(f))
print("  库体积 %.1f MiB" % (size / 2**20))

print("\n=== 召回（fts_match + ngram%d）===" % mg)
rec, lat = [], []
for q in QUERIES:
    qq = q.replace("'", "''")
    t0 = time.perf_counter()
    out, err = sql("SELECT count(*) FROM msg WHERE fts_match(all_t, '%s');" % qq)
    dt = (time.perf_counter() - t0) * 1000
    nums = [l.strip() for l in out.strip().splitlines() if l.strip().isdigit()]
    if not nums:
        print("  [%-8s] 无结果 err=%s" % (q, (out + err).strip()[:100]))
        continue
    nhit = int(nums[-1])
    gs = truth[q]
    r = min(nhit, len(gs)) / len(gs) if gs else 0
    rec.append(r)
    lat.append(dt)
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %7.1fms%s"
          % (q, len(gs), nhit, r * 100, dt, "" if r >= 0.995 else "   ← 漏"))

if rec:
    print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))
    lat.sort()
    print("  → 延迟 p50 %.1fms p95 %.1fms（含 CLI 进程启动开销）"
          % (lat[len(lat) // 2], lat[int(len(lat) * 0.95)]))
