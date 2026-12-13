#!/usr/bin/env python3
"""MySQL 9.1 ngram 召回 + 延迟（数据已导入，只测查询）。"""
import json
import subprocess
import time

SOCK = "/home/radxa/bench/run/mysql.sock"
BIN = "/home/radxa/bench/mysql"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def sql(q, db="tg", n=False, timeout=3600):
    cmd = [BIN + "/mysql", "--socket=" + SOCK, "-u", "root"]
    if db:
        cmd.append(db)
    if n:
        cmd += ["-N", "-B"]
    cmd += ["-e", q]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout.strip(), r.stderr.strip()


docs = []
for line in open("/home/radxa/bench/messages.jsonl", encoding="utf-8"):
    m = json.loads(line)
    docs.append((len(docs) + 1, (m.get("text") or ""),
                 (m.get("file_name") or "")))

truth = {}
for q in QUERIES:
    ql = q.lower()
    truth[q] = {i for i, t, f in docs
                if q in t or q in f or ql in t.lower() or ql in f.lower()}

out, _ = sql("SELECT ROUND((DATA_LENGTH+INDEX_LENGTH)/1048576,1), "
             "ROUND(INDEX_LENGTH/1048576,1), "
             "ROUND(DATA_LENGTH/1048576,2) FROM information_schema.TABLES "
             "WHERE TABLE_SCHEMA='tg' AND TABLE_NAME='msg';", n=True)
print("体积（总 MiB / 索引 MiB / 数据 MiB）:", out)

print("\n=== 召回（ngram2, BOOLEAN MODE）===")
rec = []
for q in QUERIES:
    out, err = sql("SELECT id FROM msg WHERE MATCH(body,fname) "
                   "AGAINST('+%s' IN BOOLEAN MODE);" % q, n=True)
    got = {int(x) for x in out.split()} if out else set()
    gs = truth[q]
    if not gs:
        continue
    inter = len(gs & got)
    rec.append(inter / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%"
          % (q, len(gs), len(got), inter / len(gs) * 100))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== 延迟（同一连接 50 次，服务器端）===")
for q in ["游戏", "更新", "破解", "apk", "游", "芒果"]:
    stmts = ("SELECT id FROM msg WHERE MATCH(body,fname) "
             "AGAINST('+%s' IN BOOLEAN MODE) LIMIT 5;\n" % q) * 50
    t0 = time.perf_counter()
    sql(stmts)
    dt = (time.perf_counter() - t0) * 1000 / 50
    print("  [%-8s] %.2f ms/次" % (q, dt))

print("\n=== 相关度排序 top-5 ===")
for q in ["游戏", "更新", "破解"]:
    stmts = ("SELECT id, MATCH(body,fname) AGAINST('+%s' IN BOOLEAN MODE) AS s "
             "FROM msg WHERE MATCH(body,fname) AGAINST('+%s' IN BOOLEAN MODE) "
             "ORDER BY s DESC LIMIT 5;\n" % (q, q))
    t0 = time.perf_counter()
    sql(stmts * 20)
    print("  [%-8s] %.2f ms/次" % (q, (time.perf_counter() - t0) * 1000 / 20))
