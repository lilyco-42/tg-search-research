#!/usr/bin/env python3
"""ClickHouse 26.9 text index 正确用法实测。

正确 API（文档确认）：
  hasAllTokens(col, str)  — needle 用索引的 tokenizer 分词
  hasPhrase(col, str)     — 连续短语（chinese 不支持）
  hasToken(col, str)      — 只按 ASCII 分隔，中文子词永远 0
"""
import json
import subprocess
import time

CS = "/home/radxa/bench/ch.bin"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def ch(q, timeout=3600):
    r = subprocess.run([CS, "client", "--query", q],
                       capture_output=True, text=True, timeout=timeout)
    return r.stdout.strip(), r.stderr.strip()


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

print("=== 建表（chinese + ngrams 双索引）===")
ch("DROP TABLE IF EXISTS msg")
out, err = ch("""CREATE TABLE msg (
  id UInt32, ch String, fname String, body String,
  text_all String MATERIALIZED body || ' ' || fname,
  INDEX ti_cn text_all TYPE text(tokenizer='chinese') GRANULARITY 1,
) ENGINE = MergeTree ORDER BY id""")
print("  ", err[:200] if err else "ok")

path = "/home/radxa/bench/ch_load.tsv"
with open(path, "rb") as fin:
    r = subprocess.run([CS, "client", "--query",
                        "INSERT INTO msg (id, ch, fname, body) FORMAT TSV"],
                       stdin=fin, capture_output=True, text=True, timeout=3600)
print("  导入错误:", r.stderr.strip()[:200] or "无")
out, _ = ch("SELECT count() FROM msg")
print("行数:", out)
out, _ = ch("SELECT formatReadableSize(sum(bytes_on_disk)) FROM system.parts "
            "WHERE table='msg' AND active")
print("磁盘:", out)

print("\n=== A. hasAllTokens + chinese tokenizer（推荐用法）===")
rec = []
for q in QUERIES:
    qq = q.replace("'", "\\'")
    t0 = time.perf_counter()
    out, err = ch("SELECT count() FROM msg WHERE hasAllTokens(text_all, '%s', 'chinese')" % qq)
    dt = (time.perf_counter() - t0) * 1000
    n = int(out) if out.isdigit() else -1
    gs = truth[q]
    if not gs or n < 0:
        continue
    rec.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %7.1f ms"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100, dt))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== B. hasAllTokens + ngrams 默认(3) ===")
rec2 = []
for q in QUERIES:
    qq = q.replace("'", "\\'")
    t0 = time.perf_counter()
    out, err = ch("SELECT count() FROM msg WHERE hasAllTokens(text_all, '%s', 'ngrams')" % qq)
    dt = (time.perf_counter() - t0) * 1000
    n = int(out) if out.isdigit() else -1
    gs = truth[q]
    if not gs or n < 0:
        continue
    rec2.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %7.1f ms"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100, dt))
print("  → 平均召回 %.2f%%" % (sum(rec2) / len(rec2) * 100))

print("\n=== C. LIKE（列存全扫，作为精度基准）===")
rec3 = []
for q in QUERIES:
    t0 = time.perf_counter()
    out, _ = ch("SELECT count() FROM msg WHERE text_all ILIKE '%%%s%%'" % q)
    dt = (time.perf_counter() - t0) * 1000
    n = int(out) if out.isdigit() else -1
    gs = truth[q]
    if not gs or n < 0:
        continue
    rec3.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %7.1f ms"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100, dt))
print("  → 平均召回 %.2f%%" % (sum(rec3) / len(rec3) * 100))
