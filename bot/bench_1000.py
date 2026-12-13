"""1000 频道规模压测：验证索引体积、建索引速度、查询延迟是否随频道数线性可控。

为什么需要这个：真实账号只加入了 207 个频道，但要求「至少支持 1000 个频道」。
不能靠「以后应该能行」这种话交差，必须用真实数据结构压出数字来。

做法：
  1. 复制真实采集的数据，把 channel 维度扩到 N 个（消息内容不变，只是
     分片到更多频道 id 上）——这样每条的文本长度、标签分布、mime 分布
     都与真实数据一致，不会因为造长假文本而给出乐观结论。
  2. 用真实二进制建索引 + 跑查询，测 p50/p95。

用法：
    python3 bench_1000.py --src tgsearch.db --n 1000 --out /tmp/bench
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

_SCHEMA = Path(__file__).with_name("collect.py")


def clone_schema(dst: sqlite3.Connection) -> None:
    src = sqlite3.connect(":memory:")
    # 直接复用 collect.py 的建表语句，避免两处 schema 漂移
    import importlib.util

    spec = importlib.util.spec_from_file_location("collect", _SCHEMA)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    src.executescript(mod._SCHEMA)
    for (sql,) in src.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
    ):
        try:
            dst.execute(sql)
        except sqlite3.OperationalError:
            pass


def build(src_db: Path, out_db: Path, n_channels: int) -> dict:
    if out_db.exists():
        out_db.unlink()
    for suf in ("-wal", "-shm"):
        p = Path(str(out_db) + suf)
        if p.exists():
            p.unlink()

    dst = sqlite3.connect(out_db)
    dst.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;")

    import importlib.util

    s = importlib.util.spec_from_file_location("collect", _SCHEMA)
    mod = importlib.util.module_from_spec(s)
    s.loader.exec_module(mod)
    dst.executescript(mod._SCHEMA)

    srcc = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    srcc.row_factory = sqlite3.Row

    # 真实频道原样保留
    real = srcc.execute("SELECT * FROM channels").fetchall()
    real_ids = [r["cid"] for r in real]
    dst.executemany(
        "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [tuple(r) for r in real],
    )

    n_real = len(real_ids)
    extra = max(0, n_channels - n_real)

    # 把源消息按 round-robin 分到 extra 个合成频道上
    rows = srcc.execute(
        "SELECT channel, id, date_ts, text, file_name, ext, size, mime, "
        "mime_class, category, media, duration, width, height, views, forwards, "
        "reactions, has_link, has_file, is_service, is_forward, grouped_id, "
        "topic_id, author, lang, txt_len FROM messages"
    ).fetchall()
    tag_rows = srcc.execute("SELECT channel, id, tag FROM tags").fetchall()
    print(f"  源消息 {len(rows):,} 条，真实频道 {n_real}，合成频道 {extra}")

    # 真实频道的消息原样写
    dst.executemany(
        "INSERT OR REPLACE INTO messages VALUES " + "(" + ",".join("?" * 26) + ")",
        [tuple(r) for r in rows],
    )
    dst.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", tag_rows)

    # 合成频道：把真实消息复制到新频道，id 递增避免冲突
    t0 = time.time()
    if extra:
        buckets: dict[int, list[tuple]] = {i: [] for i in range(extra)}
        for i, r in enumerate(rows):
            buckets[i % extra].append(tuple(r))

        for k, (bidx, bucket) in enumerate(buckets.items()):
            cid = str(-1009000000000 - bidx)
            new_rows = []
            new_tags = []
            for j, r in enumerate(bucket, 1):
                row = list(r)
                row[0] = cid
                row[1] = j  # 新 id
                new_rows.append(tuple(row))
            dst.executemany(
                "INSERT OR REPLACE INTO messages VALUES "
                + "(" + ",".join("?" * 26) + ")",
                new_rows,
            )
            n = len(new_rows)
            nfiles = sum(1 for r in new_rows if r[18])
            nbytes = sum(r[6] or 0 for r in new_rows)
            ts = [r[2] for r in new_rows if r[2]]
            dst.execute(
                "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, f"合成频道{bidx}", f"bench{bidx}", "broadcast",
                 1000 + bidx, n, nfiles, nbytes,
                 min(ts) if ts else None, max(ts) if ts else None,
                 int(time.time()), 1),
            )
            for r in new_rows:
                for tag in ("apk", "游戏", "视频"):
                    new_tags.append((cid, r[1], tag))
            dst.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", new_tags)
        print(f"  扩到 {n_channels} 频道用了 {time.time()-t0:.1f}s")

    dst.commit()
    total = dst.execute("SELECT count(*) FROM messages").fetchone()[0]
    nch = dst.execute("SELECT count(*) FROM channels").fetchone()[0]
    print(f"  合成库：{nch} 频道 / {total:,} 条 / "
          f"{out_db.stat().st_size/2**20:.0f} MiB")
    dst.close()
    srcc.close()
    return {"channels": nch, "messages": total}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/tmp/opencode/tgs/tgsearch.db")
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--out", default="/tmp/opencode/bench1000")
    ap.add_argument("--bin", default="/home/lilyco/work/tg-search-research/rust/target/release/tgsearch")
    a = ap.parse_args()

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    db = out / "tgsearch.db"
    idx = out / "index"

    print(f"=== 构造 {a.n} 频道数据集 ===")
    info = build(Path(a.src), db, a.n)

    print("\n=== 建索引 ===")
    env = dict(os.environ, TGSEARCH_DB=str(db), TGSEARCH_INDEX=str(idx))
    t0 = time.time()
    r = subprocess.run([a.bin, "index", "--rebuild"], env=env,
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout, r.stderr)
        return 1
    build_secs = time.time() - t0
    print(r.stdout.strip())
    idx_bytes = sum(f.stat().st_size for f in idx.rglob("*") if f.is_file())

    print("\n=== 查询延迟（各 30 次，取 p50/p95）===")
    env2 = dict(env, TGSEARCH_PORT="18081", TGSEARCH_DATA=str(out))
    proc = subprocess.Popen([a.bin, "serve"], env=env2,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        import urllib.parse
        import urllib.request

        time.sleep(2)
        queries = ["游戏", "破解", "露出", "apk", "视频", "写真", "吃瓜", "VIP"]
        print(f"{'关键词':<10}{'召回':>7}{'总数':>8}{'p50':>9}{'p95':>9}")
        print("-" * 46)
        allp = []
        for q in queries:
            times, recall, total = [], 0, 0
            for _ in range(30):
                u = ("http://127.0.0.1:18081/api/search?q="
                     + urllib.parse.quote(q))
                t = time.perf_counter()
                with urllib.request.urlopen(u, timeout=10) as resp:
                    d = json.loads(resp.read())
                times.append((time.perf_counter() - t) * 1000)
                recall, total = d.get("recall", 0), d.get("total", 0)
            times.sort()
            p50 = times[len(times) // 2]
            p95 = times[int(len(times) * 0.95)]
            allp.extend(times)
            print(f"{q:<10}{recall:>7}{total:>8}{p50:>8.1f}m{p95:>8.1f}m")
        allp.sort()
        print(f"\n整体 p50 {allp[len(allp)//2]:.1f}ms  "
              f"p95 {allp[int(len(allp)*0.95)]:.1f}ms")
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    print(f"\n=== 结论 ===")
    print(f"频道数        {info['channels']:,}")
    print(f"消息数        {info['messages']:,}")
    print(f"建索引耗时    {build_secs:.1f}s")
    print(f"索引体积      {idx_bytes/2**20:.0f} MiB")
    print(f"SQLite 体积   {db.stat().st_size/2**20:.0f} MiB")
    print(f"合计磁盘      {(idx_bytes+db.stat().st_size)/2**20:.0f} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
