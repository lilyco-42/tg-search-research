"""任意关键词搜索测试：召回 / 正确性 / 延迟 / 排序合理性。

关键点：不只报「命中多少条」，而是**逐条验证返回的文档真的包含关键词**。
否则「命中」可能全是假的（历史上就是因为分词配错导致 0% 或乱命中）。

测试维度：
  1. 中文两字词（游戏、破解、和平精英）
  2. 中文单字（游、破）
  3. ASCII 文件名片段（apk、mod、VIP、pubg）
  4. 中英混合（pubg 破解）
  5. 扩展名（.zip、.sh）
  6. 极生僻词（应返回 0，验证不瞎编）

用法：
    python3 search_test.py                # 全部跑一遍
    python3 search_test.py --limit 5      # 每个查询只取 5 条
    python3 search_test.py 游戏 apk       # 只测指定词
"""

from __future__ import annotations

import argparse
import glob
import os
import statistics
import sys
import time
from pathlib import Path

import tokens
from hybrid import HybridSearch

DATA = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
IDX = DATA / "index"

QUERIES = [
    # 中文两字 / 三字
    "游戏", "破解", "和平精英", "刀剑神域", "赛博朋克", "更新", "模块",
    # 中文单字
    "游", "破", "改",
    # ASCII 片段
    "apk", "mod", "VIP", "pubg", "zip", "sh",
    # 中英混合
    "pubg 破解", "和平精英 mod", "apk vip",
    # 扩展名与符号
    ".zip", ".sh", "1.2.3",
    # 生僻词（应为 0）
    "zzzqqqxxx", "不存在的词啊哈",
]


def check_contains(r, query: str) -> bool:
    """验证这条结果真的和查询相关。

    口径：查询的每个「词素」至少有一个出现在 body 或 fname 里。
    中文用 2-gram 判定，ASCII 用子串（大小写不敏感）。
    """
    hay = ((r.body or "") + " " + (r.fname or "")).lower()
    parts = tokens.terms(query) or tokens.grams(query)
    if not parts:
        return True
    return any(p in hay for p in parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("queries", nargs="*", help="只测这些词")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--rounds", type=int, default=7, help="延迟测量轮数")
    a = ap.parse_args()

    paths = sorted(p for p in glob.glob(str(IDX / "*.tantivy")) if os.path.isdir(p))
    catalog = IDX / "catalog.db"
    if not paths or not catalog.is_file():
        print("缺少索引", file=sys.stderr)
        return 1
    h = HybridSearch(paths, catalog)
    total_docs = h.conn.execute("SELECT count(*) FROM messages").fetchone()[0]
    print(f"索引：{len(paths)} 个频道 / {total_docs:,} 条\n")

    queries = a.queries or QUERIES
    rows = []
    bad_total = 0
    zero_q = []

    for q in queries:
        for _ in range(2):
            h.search(q, limit=a.limit)          # warmup
        ts = []
        last = None
        for _ in range(a.rounds):
            t0 = time.perf_counter()
            last, meta = h.search(q, limit=a.limit)
            ts.append((time.perf_counter() - t0) * 1000)
        ts.sort()
        p50 = statistics.median(ts)
        p95 = ts[min(len(ts) - 1, int(len(ts) * 0.95))]

        # 正确性：取更多条来验证
        wide, _ = h.search(q, limit=50)
        good = sum(1 for r in wide if check_contains(r, q))
        rate = (good / len(wide) * 100) if wide else 0.0
        if wide and rate < 100:
            bad_total += 1
        if not wide:
            zero_q.append(q)

        top = (last[0].title[:34] if last else "—")
        rows.append((q, meta["recall"], len(wide), rate, p50, p95, top))

    hdr = (f"{'查询':<16}{'召回':>6}{'返回':>6}{'相关度':>8}"
           f"{'p50':>9}{'p95':>9}  首条")
    print(hdr)
    print("-" * 108)
    for q, rec, n, rate, p50, p95, top in rows:
        flag = "" if rate >= 99.9 else " ⚠"
        print(f"{q:<16}{rec:>6}{n:>6}{rate:>7.1f}%{p50:>8.2f}m{p95:>8.2f}m  {top}{flag}")

    ok = [r for r in rows if r[3] >= 99.9]
    print("-" * 108)
    print(f"相关度 100% 的查询：{len(ok)}/{len(rows)}")
    if bad_total:
        print(f"⚠ {bad_total} 个查询存在不相关结果")
    if zero_q:
        print(f"⚠ 零结果是：{zero_q}")
    print(f"端到端 p50 中位数：{statistics.median([r[4] for r in rows]):.2f}ms")
    return 0 if bad_total == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
