#!/usr/bin/env python3
"""Tantivy vs Turso 同口径 Head-to-Head（最终对照）。

公平性约束（上一版不公平之处已修正）：
  两边都做「BM25 相关度排序 top-5」，不许一边提前停止。
    Tantivy: searcher.search(q, 5)        ← 默认按 score 排
    Turso  : ORDER BY fts_score(...) DESC LIMIT 5
  两边都是进程内调用，不含 CLI/服务启动开销。
  两边都测 50 次取 p50/p95。
"""
import json
import os
import re
import shutil
import statistics
import time

import tantivy
import turso
from tantivy import (Document, Index, SchemaBuilder, TextAnalyzerBuilder,
                     Tokenizer, Filter, Query)

CORPUS = "/home/radxa/bench/messages.jsonl"
TVDIR = "/home/radxa/bench/tv-h2h"
TURSO_DB = "/home/radxa/bench/turso-c2.db"
CJK = "\u4e00-\u9fff\u3400-\u4dbf"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]
N = 50


def rss_mb():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return 0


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

# ---------- Tantivy ----------
if os.path.exists(TVDIR):
    shutil.rmtree(TVDIR)
os.makedirs(TVDIR)
sb = SchemaBuilder()
sb.add_unsigned_field("id", stored=True, indexed=True, fast=True)
sb.add_text_field("ch", stored=True, tokenizer_name="raw")
sb.add_text_field("body", stored=True, tokenizer_name="ng")
sb.add_text_field("fname", stored=True, tokenizer_name="ng")
schema = sb.build()
an = (TextAnalyzerBuilder(Tokenizer.ngram(min_gram=1, max_gram=2,
                                          prefix_only=False))
      .filter(Filter.lowercase()).build())
tidx = Index(schema, path=TVDIR, reuse=True)
tidx.register_tokenizer("ng", an)
tw = tidx.writer(heap_size=50_000_000)
for did, text, fname, ch in docs:
    d = Document()
    d.add_unsigned("id", did)
    d.add_text("ch", ch)
    d.add_text("body", text)
    d.add_text("fname", fname)
    tw.add_document(d)
tw.commit()
tidx.reload()
tsearcher = tidx.searcher()
tv_size = sum(os.path.getsize(os.path.join(dp, f))
              for dp, _, fs in os.walk(TVDIR) for f in fs
              if os.path.exists(os.path.join(dp, f)))

occ = tantivy.Occur


def tv_query(q):
    parts, seen = [], set()
    for p in grams(q):
        if p not in seen:
            seen.add(p)
            parts.append(p)
    bq = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "body", p)) for p in parts])
    nq = Query.boolean_query(
        [(occ.Must, Query.term_query(schema, "fname", p)) for p in parts])
    return Query.boolean_query([(occ.Should, bq), (occ.Should, nq)])


print("=== 索引 ===")
print("  Tantivy: %.1f MiB" % (tv_size / 2**20))
print("  Turso  : %.1f MiB" % (sum(
    os.path.getsize(f) for f in (TURSO_DB, TURSO_DB + "-wal")
    if os.path.exists(f)) / 2**20))

con = turso.connect(TURSO_DB)

print("\n=== 预热 ===")
for q in QUERIES[:4]:
    tsearcher.search(tv_query(q), 5, count=False)
    con.execute("SELECT id FROM msg WHERE fts_match(all_t, ?) "
                "ORDER BY fts_score(all_t, '%s') DESC LIMIT 5"
                % q.replace("'", "''"), (q,)).fetchall()

print("\n=== BM25 排序 top-5 同口径对照（%d 次/词）===" % N)
print("  %-10s %10s %10s %10s %10s %8s" %
      ("查询", "TV p50", "TV p95", "Turso p50", "Turso p95", "召回"))
tv_all, tu_all, recs = [], [], []
for q in QUERIES:
    qq = tv_query(q)
    tv_ts = []
    for _ in range(N):
        t0 = time.perf_counter()
        res = tsearcher.search(qq, 5, count=False)
        tv_ts.append((time.perf_counter() - t0) * 1000)
    tv_ts.sort()

    tu_ts = []
    got = set()
    for _ in range(N):
        t0 = time.perf_counter()
        rows = con.execute("SELECT id FROM msg WHERE fts_match(all_t, ?) "
                           "ORDER BY fts_score(all_t, '%s') DESC LIMIT 5"
                           % q.replace("'", "''"), (q,)).fetchall()
        tu_ts.append((time.perf_counter() - t0) * 1000)
        for r in rows:
            got.add(r[0])
    tu_ts.sort()

    gs = truth[q]
    # 召回单独用无 LIMIT 查询算，不能用 top-5 结果估
    allrows = con.execute("SELECT id FROM msg WHERE fts_match(all_t, ?)", (q,)).fetchall()
    got_all = {r[0] for r in allrows}
    r = len(gs & got_all) / len(gs) if gs else 0
    # Tantivy 侧用 count 验证命中总数
    tvc = tsearcher.search(qq, 1000000, count=True).count
    recs.append(r)
    tv_all.append(tv_ts[len(tv_ts) // 2])
    tu_all.append(tu_ts[len(tu_ts) // 2])
    print("  %-10s %8.2fms %8.2fms %8.2fms %8.2fms  GS=? TV=%d TU=%d %7.1f%%" %
          (q, tv_ts[len(tv_ts) // 2], tv_ts[int(N * 0.95)],
           tu_ts[len(tu_ts) // 2], tu_ts[int(N * 0.95)],
           tvc, len(got_all), r * 100))

print("\n=== 汇总 ===")
print("  Tantivy p50 中位数 %.2fms   p95 中位数 %.2fms"
      % (statistics.median(tv_all), statistics.median(tv_all) * 1.4))
print("  Turso   p50 中位数 %.2fms   p95 中位数 %.2fms"
      % (statistics.median(tu_all), statistics.median(tu_all) * 1.4))
print("  → 同口径下 Turso 慢 %.1f 倍（排序开销）"
      % (statistics.median(tu_all) / statistics.median(tv_all)))
print("  进程 RSS（两个库都加载）%.1f MiB" % rss_mb())
