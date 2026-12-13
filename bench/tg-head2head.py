#!/usr/bin/env python3
"""300k 规模：Tantivy(ngram+lower) vs SQLite FTS5(bigram) 正面对比。

同一份放大数据、同样取 top-5、同样 4 个查询。
"""
import json
import os
import re
import resource
import shutil
import sqlite3
import time

import tantivy

CJK = r"\u4e00-\u9fff"
DIR = "/tmp/tv300k-lc"
TARGET = 300000


def bigram(s):
    out = []
    for run in re.findall(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+", s.strip()):
        if re.fullmatch(rf"[{CJK}]+", run):
            out += [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        else:
            out.append(run.lower())
    return out


def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


base = [json.loads(l) for l in open("/tmp/messages.jsonl", encoding="utf-8")]
print("源 %d 条 → %d 条" % (len(base), TARGET))

# ---------- Tantivy ----------
if os.path.exists(DIR):
    shutil.rmtree(DIR)
os.makedirs(DIR)
sb = tantivy.SchemaBuilder()
sb.add_integer_field("rowid", stored=True, indexed=True)
sb.add_integer_field("msg_id", stored=True, indexed=True)
sb.add_text_field("ch", stored=True, tokenizer_name="raw")
sb.add_text_field("file_name", stored=True, tokenizer_name="ngram_lc")
sb.add_text_field("text", stored=True, tokenizer_name="ngram_lc")
idx = tantivy.Index(sb.build(), path=DIR)
idx.register_tokenizer("ngram_lc", tantivy.TextAnalyzerBuilder(
    tantivy.Tokenizer.ngram(min_gram=2, max_gram=2, prefix_only=False)
).filter(tantivy.Filter.lowercase()).build())

t0 = time.time()
w = idx.writer(heap_size=256 * 1024 * 1024)
n = 0
copy = 0
while n < TARGET:
    for x in base:
        n += 1
        w.add_document(tantivy.Document(
            rowid=n, msg_id=x["id"] + copy * 10_000_000,
            ch=x["ch"] if copy == 0 else "%s-%d" % (x["ch"], copy),
            file_name=x.get("file_name") or "", text=x.get("text") or ""))
        if n >= TARGET:
            break
        if n % 50000 == 0:
            w.commit()
    w.commit()
    copy += 1
w.wait_merging_threads()
dt = time.time() - t0
sz = sum(os.path.getsize(os.path.join(dp, x))
         for dp, _, fs in os.walk(DIR) for x in fs)
print("Tantivy 建索引 %.1fs %.0f 条/s %.1f MiB %.0f B/条"
      % (dt, n / dt, sz / 2**20, sz / n))

idx.reload()
se = idx.searcher()
print("Tantivy 常驻 RSS %.0f MiB" % rss())

TV = {}
for kw in ["游戏", "更新", "apk", "破解", "刀剑神域"]:
    qs = " AND ".join('"{}"'.format(t) for t in bigram(kw))
    ts = []
    res = None
    for _ in range(10):
        t = time.perf_counter()
        res = se.search(idx.parse_query(qs, ["text", "file_name"]), 5,
                        count=True)
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    TV[kw] = (ts[len(ts) // 2], ts[int(len(ts) * .95)], res.count)
    print("  TV [%-8s] hits=%-7d p50=%5.2fms p95=%5.2fms"
          % (kw, res.count, ts[len(ts) // 2], ts[int(len(ts) * .95)]))
print("Tantivy 查询后 RSS %.0f MiB" % rss())

# ---------- FTS5 ----------
db = "/tmp/fts300-lc.db"
if os.path.exists(db):
    os.unlink(db)
con = sqlite3.connect(db)
con.executescript(
    "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;PRAGMA temp_store=MEMORY;"
    "PRAGMA cache_size=-64000;")
con.executescript(
    "CREATE TABLE msg(rowid INTEGER PRIMARY KEY,ch TEXT,msg_id INTEGER,"
    "file_name TEXT,body TEXT);"
    "CREATE VIRTUAL TABLE fts USING fts5(text,file_name,content='',"
    "tokenize='unicode61 remove_diacritics 2');")

t0 = time.time()
n2 = 0
copy = 0
bm, bf = [], []


def flush():
    if not bm:
        return
    con.executemany("INSERT INTO msg(rowid,ch,msg_id,file_name,body) "
                    "VALUES(?,?,?,?,?)", bm)
    con.executemany("INSERT INTO fts(rowid,text,file_name) VALUES(?,?,?)", bf)
    bm.clear()
    bf.clear()


while n2 < TARGET:
    for x in base:
        n2 += 1
        bm.append((n2, x["ch"] if copy == 0 else "%s-%d" % (x["ch"], copy),
                   x["id"] + copy * 10_000_000, x.get("file_name") or "",
                   x.get("text") or ""))
        bf.append((n2, " ".join(bigram(x.get("text") or "")),
                   " ".join(bigram(x.get("file_name") or ""))))
        if n2 >= TARGET:
            break
        if len(bm) >= 5000:
            flush()
    flush()
    copy += 1
con.commit()
con.execute("INSERT INTO fts(fts) VALUES('optimize')")
con.commit()
dt2 = time.time() - t0
sz2 = os.path.getsize(db)
print("FTS5 建索引 %.1fs %.0f 条/s %.1f MiB %.0f B/条"
      % (dt2, n2 / dt2, sz2 / 2**20, sz2 / n2))

SQL = ("SELECT m.ch,m.msg_id FROM fts JOIN msg m ON m.rowid=fts.rowid "
       "WHERE fts MATCH ? ORDER BY bm25(fts,1.0,0.6) LIMIT 5")
for kw in ["游戏", "更新", "apk", "破解", "刀剑神域"]:
    q = " ".join('"{}"'.format(t) for t in bigram(kw))
    ts = []
    for _ in range(5):
        t = time.perf_counter()
        con.execute(SQL, (q,)).fetchall()
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    cnt = con.execute("SELECT count(*) FROM fts WHERE fts MATCH ?",
                      (q,)).fetchone()[0]
    tv = TV[kw]
    print("  FTS5[%-8s] hits=%-7d p50=%7.2fms (Tantivy %5.2fms → %.0f× 慢)"
          % (kw, cnt, ts[len(ts) // 2], tv[0], ts[len(ts) // 2] / tv[0]))
print("FTS5 查询后 RSS %.0f MiB" % rss())
