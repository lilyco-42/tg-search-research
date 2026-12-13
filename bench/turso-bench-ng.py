#!/usr/bin/env python3
"""Turso 全量实测 —— 正确使用 ngram 分词器。

Turso 的 FTS 底层就是 Tantivy，且源码明确支持：
  WITH (tokenizer='ngram', min_gram=2, max_gram=2)
上一轮用默认分词器（空格切分）测出 0.8% 召回，属于配置失误，不是引擎缺陷。
"""
import json
import os
import subprocess
import time

B = "/tmp/t84/turso_cli-aarch64-unknown-linux-gnu/tursodb"
DB = "/tmp/tng.db"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def run(stmt, timeout=7200):
    r = subprocess.run(
        [B, "--experimental-index-method", DB],
        input=stmt, capture_output=True, text=True, timeout=timeout)
    return r.stdout, r.stderr


def rows(out):
    """从 tursodb 表格输出里抓第一个数字列。"""
    res = []
    for line in out.splitlines():
        s = line.strip()
        if not s.startswith("│"):
            continue
        parts = [p.strip() for p in s.strip("│").split("│")]
        for p in parts:
            if p.isdigit():
                res.append(int(p))
                break
    return res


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

for suf in ("", "-wal", "-shm", "-journal"):
    try:
        os.unlink(DB + suf)
    except OSError:
        pass

# ---------- 建表 + ngram FTS ----------
ddl = """
CREATE TABLE msg (id INT PRIMARY KEY, ch TEXT, body TEXT, fname TEXT);
CREATE INDEX mi ON msg USING fts (body, fname)
  WITH (tokenizer='ngram', min_gram=2, max_gram=2);
"""
out, err = run(ddl)
print("建表:", "ok" if "×" not in (out + err) else (out + err)[:300])

# ---------- 导入 ----------
sql = open("/tmp/turso_ng_load.sql", encoding="utf-8").read()
print("导入 SQL %.1f MiB" % (len(sql.encode()) / 2**20))
t0 = time.time()
out, err = run(sql)
dt = time.time() - t0
bad = [l for l in (out + err).splitlines() if "×" in l or "error" in l.lower()]
print("导入 %.1fs  %.0f 条/s  错误 %d" % (dt, len(docs) / dt, len(bad)))
if bad:
    print("  首例:", bad[0][:180])

out, _ = run("SELECT count(*) FROM msg;")
print("行数:", rows(out)[:1])
print("库体积 %.1f MiB"
      % (sum(os.path.getsize(DB + s) for s in ("", "-wal")
             if os.path.exists(DB + s)) / 2**20))

# ---------- 召回 ----------
print("\n=== 召回（ngram2 分词器）===")
rec = []
for q in QUERIES:
    qq = q.replace("'", "''")
    out, err = run("SELECT id FROM msg WHERE fts_match(body, fname, '%s');" % qq)
    got = set(rows(out))
    gs = truth[q]
    if not gs:
        continue
    inter = len(gs & got)
    rec.append(inter / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%"
          % (q, len(gs), len(got), inter / len(gs) * 100))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

# ---------- 延迟（进程内，排除启动开销不可行 → 用单进程批查询取均值）----------
print("\n=== 延迟（同一进程内连续 20 次）===")
for q in ["游戏", "更新", "破解", "芒果", "apk", "游"]:
    stmt = "".join(
        "SELECT count(*) FROM msg WHERE fts_match(body, fname, '%s');\n" % q
        for _ in range(20))
    t0 = time.perf_counter()
    run(stmt, timeout=1800)
    dt = (time.perf_counter() - t0) * 1000 / 20
    print("  [%-8s] %.2f ms/次（含进程启动摊薄）" % (q, dt))
