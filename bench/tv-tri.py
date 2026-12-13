#!/usr/bin/env python3
"""Tantivy 三种 ngram 配置的召回/体积/延迟三角权衡。

上一版失败原因（已定位）：
  term_query() 不做分析，传入 "apk" 是**原始串**，而索引侧
  ngram(2,2) 把 "apk" 存成了 "ap"+"pk"。所以 "apk" 永远查不到。
  正确做法是查询侧跑同一个 analyzer（parse_query），或手工切同款 ngram。

配置：
  A  ngram(2,2)  + 查询侧手工切 2-gram
  B  ngram(1,2)  + 查询侧手工切 1/2-gram   ← 能补单字「游」
  C  ngram(2,2)  + parse_query（走 analyzer）
"""
import json
import os
import re
import shutil
import time

import tantivy
from tantivy import (Document, Index, SchemaBuilder, TextAnalyzerBuilder,
                     Tokenizer, Filter, Query)

CORPUS = "/home/radxa/bench/messages.jsonl"
CJK = "\u4e00-\u9fff\u3400-\u4dbf"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def grams(s, lo, hi):
    """与索引侧 ngram(lo,hi) 完全一致的切分：逐 run 生成 lo..hi gram。"""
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

lats_all = {}


def build(tag, lo, hi):
    d = "/home/radxa/bench/tv-%s" % tag
    if os.path.exists(d):
        shutil.rmtree(d)
    os.makedirs(d)

    sb = SchemaBuilder()
    sb.add_unsigned_field("id", stored=True, indexed=True, fast=True)
    sb.add_text_field("ch", stored=True, tokenizer_name="raw")
    sb.add_text_field("body", stored=True, tokenizer_name="ng")
    sb.add_text_field("fname", stored=True, tokenizer_name="ng")
    schema = sb.build()

    an = (TextAnalyzerBuilder(Tokenizer.ngram(min_gram=lo, max_gram=hi,
                                              prefix_only=False))
          .filter(Filter.lowercase()).build())
    idx = Index(schema, path=d, reuse=True)
    idx.register_tokenizer("ng", an)

    w = idx.writer(heap_size=50_000_000)
    t0 = time.time()
    for did, text, fname, ch in docs:
        doc = Document()
        doc.add_unsigned("id", did)
        doc.add_text("ch", ch)
        doc.add_text("body", text)
        doc.add_text("fname", fname)
        w.add_document(doc)
    w.commit()
    idx.reload()
    bs = time.time() - t0

    size = 0
    for dp, _, fs in os.walk(d):
        for f in fs:
            try:
                size += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return idx, schema, bs, size


def evaluate(name, idx, schema, lo, hi, size, bs):
    s = idx.searcher()
    occ = tantivy.Occur
    rec, lat = [], []
    rows = []
    for q in QUERIES:
        parts = grams(q, lo, hi)
        # 去重，保持顺序
        seen, uniq = set(), []
        for p in parts:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        body_q = Query.boolean_query(
            [(occ.Must, Query.term_query(schema, "body", p)) for p in uniq])
        name_q = Query.boolean_query(
            [(occ.Must, Query.term_query(schema, "fname", p)) for p in uniq])
        any_q = Query.boolean_query([(occ.Should, body_q), (occ.Should, name_q)])
        t0 = time.perf_counter()
        res = s.search(any_q, 5, count=True)
        dt = (time.perf_counter() - t0) * 1000
        n = res.count
        gs = truth[q]
        r = min(n, len(gs)) / len(gs) if gs else 0
        rec.append(r)
        lat.append(dt)
        rows.append((q, len(gs), n, r * 100, dt))
    lat.sort()
    avg = sum(rec) / len(rec) * 100
    lats_all[name] = lat

    print("\n=== %s ===" % name)
    print("  建索引 %.2fs  %.1f MiB  %.0f B/条"
          % (bs, size / 2**20, size / len(docs)))
    for q, gs, n, r, dt in rows:
        flag = "" if r >= 99.5 else "   ← 漏"
        print("  [%-8s] GS=%-5d 命中=%-5d %6.2f%%  %6.2fms%s"
              % (q, gs, n, r, dt, flag))
    print("  → 平均召回 %.2f%%  p50 %.2fms  p95 %.2fms  最大 %.2fms"
          % (avg, lat[len(lat) // 2],
             lat[int(len(lat) * 0.95)] if len(lat) > 2 else lat[-1],
             lat[-1]))
    return avg, size


res = {}
for tag, lo, hi, label in [
    ("a22", 2, 2, "A  ngram(2,2) + 查询侧切同款 2-gram"),
    ("b12", 1, 2, "B  ngram(1,2) + 查询侧切 1/2-gram（补单字）"),
]:
    idx, schema, bs, size = build(tag, lo, hi)
    avg, size = evaluate(label, idx, schema, lo, hi, size, bs)
    res[tag] = (avg, size)

print("\n" + "=" * 62)
print("%-34s %10s %10s" % ("配置", "平均召回", "索引体积"))
for tag, (avg, size) in res.items():
    print("%-34s %9.2f%% %8.1f MiB" % (tag, avg, size / 2**20))
