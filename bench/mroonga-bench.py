#!/usr/bin/env python3
"""MariaDB + Mroonga 实测：CJK-ready 全文索引。"""
import json
import subprocess
import time

PW = "radxa"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai"]


def sql(q, db="tgtest", timeout=600):
    r = subprocess.run(
        ["sudo", "-S", "-p", "", "mariadb", "-N", "-B", db, "-e", q],
        input=PW + "\n", capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        return "ERR:" + (r.stderr or "").strip()[:200]
    return r.stdout.strip()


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

print("=== 建 Mroonga 表 ===")
print(sql("""
DROP TABLE IF EXISTS msg_m;
CREATE TABLE msg_m (
  id INT PRIMARY KEY, ch VARCHAR(32), msg_id BIGINT,
  file_name TEXT, body LONGTEXT,
  FULLTEXT KEY ft (body, file_name)
) ENGINE=Mroonga DEFAULT CHARSET=utf8mb4
  COMMENT='tokenizer=TokenBigram,normalizer=NormalizerAuto';
"""))

t0 = time.time()
print("导入:", sql("""
LOAD DATA LOCAL INFILE '/tmp/gr_load.tsv' INTO TABLE msg_m
FIELDS TERMINATED BY '\\t' LINES TERMINATED BY '\\n'
(id, ch, msg_id, file_name, body);
"""))
print("导入耗时 %.1fs" % (time.time() - t0))
print("行数:", sql("SELECT COUNT(*) FROM msg_m;"))
print("体积 MiB:", sql(
    "SELECT ROUND((DATA_LENGTH+INDEX_LENGTH)/1048576,1) FROM information_schema.TABLES"
    " WHERE TABLE_SCHEMA='tgtest' AND TABLE_NAME='msg_m';"))
print("索引 MiB:", sql(
    "SELECT ROUND(INDEX_LENGTH/1048576,1) FROM information_schema.TABLES"
    " WHERE TABLE_SCHEMA='tgtest' AND TABLE_NAME='msg_m';"))

print()
print("=== 中文命中 ===")
for kw in ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域", "游"]:
    print("  [%-8s] %s" % (kw, sql(
        "SELECT COUNT(*) FROM msg_m WHERE MATCH(body,file_name) "
        "AGAINST('%s' IN BOOLEAN MODE);" % kw)))

print()
print("=== 召回 ===")
rec = []
for kw in QUERIES:
    ts = []
    out = ""
    for _ in range(3):
        t = time.perf_counter()
        out = sql("SELECT id FROM msg_m WHERE MATCH(body,file_name) "
                  "AGAINST('+%s' IN BOOLEAN MODE);" % kw)
        ts.append((time.perf_counter() - t) * 1000)
    if out.startswith("ERR"):
        print("  [%-8s] %s" % (kw, out))
        continue
    got = {int(x) for x in out.split()} if out else set()
    gs = truth[kw]
    if not gs:
        continue
    inter = len(gs & got)
    rec.append(inter / len(gs))
    ts.sort()
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%5.1f%%  p50=%6.1fms"
          % (kw, len(gs), len(got), inter / len(gs) * 100, ts[len(ts) // 2]))
if rec:
    print("  → 平均召回 %.1f%%" % (sum(rec) / len(rec) * 100))
