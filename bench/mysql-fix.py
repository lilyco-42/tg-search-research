#!/usr/bin/env python3
"""MySQL 修正版：一次连接、一次查询，用 BENCHMARK 或者循环表驱动。"""
import json
import subprocess
import time

SOCK = "/home/radxa/bench/run/mysql.sock"
BIN = "/home/radxa/bench/mysql"
QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]


def sql(q, db="tg", n=False, timeout=3600, extra=()):
    cmd = [BIN + "/mysql", "--socket=" + SOCK, "-u", "root"]
    if db:
        cmd.append(db)
    if n:
        cmd += ["-N", "-B"]
    cmd += list(extra) + ["-e", q]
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


def one_query(q, n=50):
    """用 PROCEDURE 在服务器端循环，测真实查询耗时。"""
    proc = """
DROP PROCEDURE IF EXISTS bench_loop;
CREATE PROCEDURE bench_loop(IN kw VARCHAR(64), IN n INT)
BEGIN
  DECLARE i INT DEFAULT 0;
  DECLARE c INT DEFAULT 0;
  WHILE i < n DO
    SELECT COUNT(*) INTO c FROM msg
      WHERE MATCH(body,fname) AGAINST(kw IN BOOLEAN MODE);
    SET i = i + 1;
  END WHILE;
END;
"""
    sql(proc)
    t0 = time.perf_counter()
    sql("CALL bench_loop('+%s', %d);" % (q, n), n=True)
    return (time.perf_counter() - t0) * 1000 / n


print("=== 召回 & 延迟（PROCEDURE 服务器端循环 50 次）===")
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
    ms = one_query(q)
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%  %6.2f ms"
          % (q, len(gs), len(got), inter / len(gs) * 100, ms))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))
