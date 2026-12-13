#!/usr/bin/env python3
"""Redis Stack RediSearch 中文全量实测（LANGUAGE chinese）。"""
import json
import socket
import time


def conn():
    return socket.create_connection(("127.0.0.1", 6380), timeout=120)


def enc(*args):
    out = b"*%d\r\n" % len(args)
    for a in args:
        if not isinstance(a, bytes):
            a = str(a).encode()
        out += b"$%d\r\n%s\r\n" % (len(a), a)
    return out


def read(f):
    line = f.readline()
    if not line:
        return None
    t, rest = line[:1], line[1:].strip()
    if t == b"+":
        return rest.decode()
    if t == b"-":
        return "ERR:" + rest.decode()
    if t == b":":
        return int(rest)
    if t == b"$":
        n = int(rest)
        if n < 0:
            return None
        return f.read(n + 2)[:-2].decode("utf-8", "replace")
    if t == b"*":
        n = int(rest)
        return [read(f) for _ in range(n)] if n >= 0 else None
    return rest.decode()


QUERIES = ["游戏", "更新", "破解", "芒果", "简介", "刀剑神域",
           "安卓", "会员", "视频", "小说", "下载", "免费",
           "apk", "mod", "VIP", "ai", "游", "破解版"]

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

c = conn()
f = c.makefile("rb")
print("DROP:", read(c.makefile("rb")) if False else "")
c.sendall(enc("FT.DROPINDEX", "big", "DD"))
f.readline()
c.sendall(enc("FT.CREATE", "big", "ON", "HASH", "PREFIX", "1", "doc:",
              "LANGUAGE", "chinese", "SCHEMA",
              "body", "TEXT", "WEIGHT", "1", "fname", "TEXT", "WEIGHT", "2"))
print("FT.CREATE:", read(f.readline() and c.makefile("rb")) if False else "")
r = f.readline()
print("create:", r[:40])

print("=== 导入 %d 条 ===" % len(docs))
t0 = time.time()
batch, buf = 0, b""
for idx, text, fname in docs:
    buf += enc("HSET", "doc:%d" % idx, "body", text, "fname", fname)
    batch += 1
    if batch >= 300:
        c.sendall(buf)
        for _ in range(batch):
            read(f)
        batch, buf = 0, b""
if batch:
    c.sendall(buf)
    for _ in range(batch):
        read(f)
dt = time.time() - t0
print("导入 %.1fs  %.0f 条/s" % (dt, len(docs) / dt))

c.sendall(enc("DBSIZE"))
print("DBSIZE:", read(f))
c.sendall(enc("FT.INFO", "big"))
info = read(f)
try:
    d = dict(zip(info[::2], info[1::2]))
    print("索引内存 %.2f MiB" % float(d.get("inverted_sz_mb", 0)))
    print("总内存 %.2f MiB" % float(d.get("total_indexing_time", 0)))
except Exception:
    pass

print("\n=== 召回 ===")
rec = []
for q in QUERIES:
    c.sendall(enc("FT.SEARCH", "big", q, "NOCONTENT", "LIMIT", "0", "1"))
    r = read(f)
    try:
        n = int(r[0]) if isinstance(r, list) else -1
    except Exception:
        n = -1
    gs = truth[q]
    if not gs or n < 0:
        continue
    rec.append(min(n, len(gs)) / len(gs))
    print("  [%-8s] GS=%-5d 命中=%-5d 召回=%6.2f%%%s"
          % (q, len(gs), n, min(n, len(gs)) / len(gs) * 100,
             "  ←超真值" if n > len(gs) else ""))
print("  → 平均召回 %.2f%%" % (sum(rec) / len(rec) * 100))

print("\n=== 延迟（top-5，含 score 排序，50 次）===")
for q in ["游戏", "更新", "破解", "apk", "游"]:
    ts = []
    for _ in range(50):
        t = time.perf_counter()
        c.sendall(enc("FT.SEARCH", "big", q, "LIMIT", "0", "5"))
        read(f)
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    print("  [%-8s] p50=%6.2fms p95=%6.2fms"
          % (q, ts[len(ts) // 2], ts[int(len(ts) * 0.95)]))
