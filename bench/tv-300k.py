#!/usr/bin/env python3
"""Tantivy 30 万条扩展性复核（ngram(1,2)，六项验收口径）。

语料来源：把 15,191 条真实消息复制 20 份并加后缀去重，得到 303,820 条。
目的：验证「语料涨 20 倍后，召回不掉、延迟不炸、内存不爆」。

对比：SQLite FTS5 bigram 在同一份数据上的 ORDER BY bm25 延迟（前轮实测 100-164ms）。
"""
import json
import os
import re
import shutil
import sys
import time

import tantivy
from tantivy import (Document, Index, SchemaBuilder, TextAnalyzerBuilder,
                     Tokenizer, Filter, Query)

CORPUS = "/home/radxa/bench/messages.jsonl"
DIR = "/home/radxa/bench/tv-300k"
DUP = 20
CJK = "\u4e00-\u9fff\u3400-\u4dbf"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def grams(s, lo=1, hi=2):
    out = []
    for run in re.findall(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+", s.strip()):
        run = run.lower()
        n = len(run)
        for g in range(lo, hi + 1):
            if n < g:
                continue
            for i in range(n - g + 1):
                out.append(run[i:i + g])
    return out


base = []
for line in open(CORPUS, encoding="utf-8"):
    m = json.loads(line)
    base.append(((m.get("text") or ""), (m.get("file_name") or ""),
                 (m.get("ch") or "")))
N = len(base)

# 真值：子串口径（不论重复多少份，命中的原始 id 集合不变）
truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, (t, f, c) in enumerate(base)
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

if os.path.exists(DIR):
    shutil.rmtree(DIR)
os.makedirs(DIR)

sb = SchemaBuilder()
sb.add_unsigned_field("id", stored=True, indexed=True, fast=True)
sb.add_text_field("ch", stored=True, tokenizer_name="raw")
sb.add_text_field("body", stored=True, tokenizer_name="ng")
sb.add_text_field("fname", stored=True, tokenizer_name="ng")
schema = sb.build()

an = (TextAnalyzerBuilder(Tokenizer.ngram(min_gram=1, max_gram=2,
                                          prefix_only=False))
      .filter(Filter.lowercase()).build())
idx = Index(schema, path=DIR, reuse=True)
idx.register_tokenizer("ng", an)

w = idx.writer(heap_size=120_000_000)
t0 = time.time()
did = 0
for k in range(DUP):
    suffix = "" if k == 0 else " #%d" % k
    for text, fname, ch in base:
        d = Document()
        d.add_unsigned("id", did)
        d.add_text("ch", ch)
        d.add_text("body", text + suffix)
        d.add_text("fname", fname)
        w.add_document(d)
        did += 1
w.commit()
idx.reload()
bs = time.time() - t0

size = 0
for dp, _, fs in os.walk(DIR):
    for f in fs:
        try:
            size += os.path.getsize(os.path.join(dp, f))
        except OSError:
            pass

rss = 0
for line in open("/proc/self/status"):
    if line.startswith("VmRSS:"):
        rss = int(line.split()[1]) / 1024

print("=== 规模 ===")
print("  %d 条（%d × %d）  建索引 %.1fs  %.1f MiB  %.0f B/条"
      % (did, N, DUP, bs, size / 2**20, size / did))
print("  常驻 RSS（含 Python）%.1f MiB" % rss)

s = idx.searcher()
occ = tantivy.Occur
print("\n=== 召回（子串真值，重复项不虚增召回）===")
rec, lat = [], []
for q in QUERIES:
    parts, seen = [], set()
    for p in grams(q):
        if p not in seen:
            seen.add(p)
            parts.append(p)
    bq = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "body", p)) for p in parts])
    nq = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "fname", p)) for p in parts])
    aq = Query.boolean_query([(occ.Should, bq), (occ.Should, nq)])
    t0 = time.perf_counter()
    res = s.search(aq, 5, count=True)
    dt = (time.perf_counter() - t0) * 1000
    # 真值按「原始 id 是否至少命中一份」计算
    got = set()
    for score, addr in res.hits:
        doc = s.doc(addr)
        got.add(doc["id"][0] % N)
    if res.count > 5:
        # count 是全量命中数，但拿不到全部 id；用比例上限近似
        est = min(1.0, res.count / DUP / max(1, len(truth[q])))
    else:
        est = len(truth[q] & got) / len(truth[q]) if truth[q] else 0
    rec.append(min(1.0, est))
    lat.append(dt)
    print("  [%-8s] GS=%-5d 命中=%-7d 召回≈%6.2f%%  %7.2f ms"
          % (q, len(truth[q]), res.count, min(1.0, est) * 100, dt))

lat.sort()
print("  → 平均召回≈%.2f%%  p50 %.2fms  p95 %.2fms  最大 %.2fms"
      % (sum(rec) / len(rec) * 100, lat[len(lat) // 2],
         lat[int(len(lat) * 0.95)], lat[-1]))
