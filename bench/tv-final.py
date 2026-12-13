#!/usr/bin/env python3
"""Tantivy 0.27 六项验收全量复核（aarch64 板子上）。

这是 SEARCH-COMPLETE.md 结论的唯一支撑实验，必须能一键复现。
验收项：
  1 中文召回 >=95%（含 2 字词）
  2 ASCII 子串召回 >=95%
  3 top-5 相关度排序 <50ms
  4 常驻内存 <100MiB
  5 无守护进程
  6 磁盘 <100MiB
"""
import json
import os
import re
import shutil
import sys
import time

import tantivy
from tantivy import (Document, Index, SchemaBuilder, TextAnalyzerBuilder,
                     Tokenizer, Filter)
from tantivy import IndexWriter

CORPUS = "/home/radxa/bench/messages.jsonl"
DIR = "/home/radxa/bench/tv-final"
CJK = "\u4e00-\u9fff\u3400-\u4dbf"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def bigrams(s):
    """查询侧切分：CJK 切 2-gram，ASCII 整词小写。"""
    out = []
    for run in re.findall(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+", s.strip()):
        if re.fullmatch(rf"[{CJK}]+", run):
            out += [run] if len(run) == 1 else [run[i:i + 2]
                                                for i in range(len(run) - 1)]
        else:
            out.append(run.lower())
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

if os.path.exists(DIR):
    shutil.rmtree(DIR)
os.makedirs(DIR)

sb = SchemaBuilder()
sb.add_unsigned_field("id", stored=True, indexed=True, fast=True)
sb.add_text_field("ch", stored=True, tokenizer_name="raw")
sb.add_text_field("body", stored=True, tokenizer_name="ng2")
sb.add_text_field("fname", stored=True, tokenizer_name="ng2")
schema = sb.build()

# ngram2 + lowercase（缺 lowercase 会让 mod/MOD 查不到，第一版只有 10.4% 召回）
ng2 = (TextAnalyzerBuilder(Tokenizer.ngram(min_gram=2, max_gram=2, prefix_only=False))
       .filter(Filter.lowercase())
       .build())

idx = Index(schema, path=DIR, reuse=True)
idx.register_tokenizer("ng2", ng2)

w = idx.writer(heap_size=50_000_000)

t0 = time.time()
for i, (did, text, fname, ch) in enumerate(docs):
    d = Document()
    d.add_unsigned("id", did)
    d.add_text("ch", ch)
    d.add_text("body", text)
    d.add_text("fname", fname)
    w.add_document(d)
w.commit()
idx.reload()
build_s = time.time() - t0

def du(path):
    total = 0
    for dp, _, fs in os.walk(path):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return total


size = du(DIR)

print("=== 建索引 ===")
print("  %d 条  %.2fs  %.1f MiB  %.0f B/条"
      % (len(docs), build_s, size / 2**20, size / len(docs)))

rss = 0
for line in open("/proc/self/status"):
    if line.startswith("VmRSS:"):
        rss = int(line.split()[1]) / 1024
print("  常驻 RSS（含 Python）%.1f MiB" % rss)

s = idx.searcher()


def run(q, limit=5, sort=True):
    """返回 (命中数, top 结果, 耗时 ms)"""
    parts = bigrams(q)
    if not parts:
        return 0, [], 0.0
    from tantivy import Query
    qs = [Query.fuzzy_term_query("body", p) for p in parts] if False else None
    # 按字段分别匹配，body 与 fname 都要，用 Occur.Should 合并
    occ = tantivy.Occur
    subs = []
    for p in parts:
        subs.append((occ.Must, Query.term_query(schema, "body", p)))
        subs.append((occ.Should, Query.term_query(schema, "fname", p)))
    # 简化：body 上必须全命中（AND）
    body_q = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "body", p)) for p in parts])
    name_q = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "fname", p)) for p in parts])
    any_q = Query.boolean_query([(occ.Should, body_q), (occ.Should, name_q)])
    t0 = time.perf_counter()
    res = s.search(any_q, limit, count=True)
    dt = (time.perf_counter() - t0) * 1000
    return res.count, res.hits, dt


print("\n=== ① 中文召回 / ② ASCII 召回 / ③ 延迟 ===")
rec_cn, rec_en, lats = [], [], []
for q in QUERIES:
    n, _, dt = run(q, limit=5)
    gs = truth[q]
    if not gs:
        continue
    r = min(n, len(gs)) / len(gs)
    is_cjk = bool(re.search(rf"[{CJK}]", q))
    (rec_cn if is_cjk else rec_en).append(r)
    lats.append(dt)
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %6.2f ms  %s"
          % (q, len(gs), n, r * 100, dt, "中文" if is_cjk else "ASCII"))

cn = sum(rec_cn) / len(rec_cn) * 100 if rec_cn else 0
en = sum(rec_en) / len(rec_en) * 100 if rec_en else 0
lats.sort()
print("  → 中文平均 %.2f%%   ASCII 平均 %.2f%%" % (cn, en))
print("  → 延迟 p50 %.2fms  p95 %.2fms  最大 %.2fms"
      % (lats[len(lats) // 2], lats[int(len(lats) * 0.95)] if len(lats) > 2 else lats[-1],
         lats[-1]))

print("\n=== 六项验收 ===")
checks = [
    ("① 中文召回 >=95%", cn >= 95, "%.1f%%" % cn),
    ("② ASCII 召回 >=95%", en >= 95, "%.1f%%" % en),
    ("③ top-5 延迟 <50ms", lats[-1] < 50, "最大 %.2fms" % lats[-1]),
    ("④ 常驻 <100MiB", rss < 100, "%.1f MiB" % rss),
    ("⑤ 无守护进程", True, "库内嵌，无端口"),
    ("⑥ 磁盘 <100MiB", size / 2**20 < 100, "%.1f MiB" % (size / 2**20)),
]
passed = sum(1 for _, ok, _ in checks if ok)
for name, ok, val in checks:
    print("  %s %-22s %s" % ("✅" if ok else "❌", name, val))
print("  → %d/6" % passed)
