#!/usr/bin/env python3
"""MongoDB text index 中文全量实测。

MongoDB Community 的 text index 只支持有限语言（无中文分词器），
且没有 ngram tokenizer —— 这是核心限制，本脚本量化它的影响。
"""
import json
import subprocess
import time

MSH = "/tmp/msh/usr/bin/mongosh"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def mongo(js, timeout=1800):
    with open("/tmp/_m.js", "w", encoding="utf-8") as f:
        f.write(js)
    r = subprocess.run([MSH, "--quiet", "--host", "127.0.0.1:27017",
                        "--file", "/tmp/_m.js"], capture_output=True, text=True,
                       timeout=timeout)
    return r.stdout.strip(), r.stderr.strip()


docs = []
for line in open("/tmp/messages.jsonl", encoding="utf-8"):
    m = json.loads(line)
    docs.append((len(docs) + 1, (m.get("text") or ""),
                 (m.get("file_name") or ""),
                 (m.get("ch") or "")))

truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, t, f, c in docs
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

# 建索引：default_language none（不丢停用词），配 weights
setup = """
db = db.getSiblingDB("tg");
db.msg.drop();
db.msg.createIndex({body: "text", fname: "text"},
  {default_language: "none",
   weights: {body: 1, fname: 2}});
"""
out, err = mongo(setup)
print("建索引:", out or err[:200])

# 分批导入（mongosh 单次 eval 太大）
B = 2000
t0 = time.time()
for i in range(0, len(docs), B):
    recs = []
    for idx, text, fname, ch in docs[i:i + B]:
        recs.append({"id": idx, "body": text, "fname": fname, "ch": ch})
    js = ("db = db.getSiblingDB('tg');"
          "db.msg.insertMany(%s, {ordered: false});" % json.dumps(recs,
                                                                 ensure_ascii=False))
    out, err = mongo(js)
    if err and "error" in err.lower():
        print("  批次 %d 出错: %s" % (i, err[:200]))
        break
    if (i // B) % 3 == 0:
        print("  %d / %d  (%.0fs)" % (min(i + B, len(docs)), len(docs),
                                      time.time() - t0))
dt = time.time() - t0
print("导入 %d 条 %.1fs" % (len(docs), dt))

out, _ = mongo("db=db.getSiblingDB('tg'); print(db.msg.countDocuments({}));")
print("行数:", out)
out, _ = mongo("db=db.getSiblingDB('tg');"
               "var s=db.msg.storageSize(); var i=db.msg.totalIndexSize();"
               "print(JSON.stringify({data:s, index:i, total:s+i}));")
print("体积:", out)

print("\n=== 召回 ===")
rec = []
for q in QUERIES:
    js = ('db=db.getSiblingDB("tg");'
          'print(db.msg.countDocuments({$text:{$search:"%s"}}));'
          % q.replace('"', '\\"'))
    out, err = mongo(js)
    try:
        n = int(out.split()[-1])
    except Exception:
        n = -1
    gs = truth[q]
    if not gs or n < 0:
        continue
    rec.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%%s"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100,
             "  ←超过真值(子串语义)" if n > len(gs) else ""))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== 延迟（text score 排序 top-5，30 次均值）===")
for q in ["游戏", "apk", "破解"]:
    js = ('db=db.getSiblingDB("tg");'
          'var t=Date.now();'
          'for(var i=0;i<30;i++){'
          ' db.msg.find({$text:{$search:"%s"}},'
          '   {score:{$meta:"textScore"}}).sort({score:{$meta:"textScore"}})'
          '.limit(5).toArray();}'
          'print((Date.now()-t)/30);' % q)
    out, err = mongo(js)
    print("  [%-8s] %s ms/次" % (q, out.split()[-1] if out else "ERR"))
