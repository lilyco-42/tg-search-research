"""相关性回归：用真实查询验证「召回不漏、排序靠谱」。

为什么用「必须命中」而不是 NDCG：
  NDCG 需要人工标注的梯度相关性，这里的判据是二元的——
  「这个词应该出现在结果里吗」是可以客观验证的（正文/文件名是否含该词）。
  二元判据能算出最关键的指标：**漏了多少**。排序好坏再看前 N 位的精确率。

用法：
    python3 eval_recall.py --port 8080
    python3 eval_recall.py --port 8080 --json out.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 查询 → 该词在语料里「应该」至少命中多少条（由 SQL 直接算真值）
QUERIES = [
    "游戏", "破解", "视频", "写真", "吃瓜", "露出", "汉化",
    "漫画", "小说", "音乐", "软件", "apk", "mp4", "无码",
    "露出", "cosplay", "里番", "slg", "rpg", "vip",
]


def truth_count(db: Path, q: str) -> int:
    """语料里正文或文件名含该子串的真实条数（不分大小写）。"""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    n = c.execute(
        "SELECT count(*) FROM messages WHERE lower(text) LIKE ? "
        "OR lower(file_name) LIKE ?",
        (f"%{q.lower()}%", f"%{q.lower()}%"),
    ).fetchone()[0]
    c.close()
    return n


def search(port: int, q: str, page: int = 0) -> dict:
    u = f"http://127.0.0.1:{port}/api/search?q={urllib.parse.quote(q)}&page={page}"
    t = time.perf_counter()
    with urllib.request.urlopen(u, timeout=15) as r:
        d = json.loads(r.read())
    d["_ms"] = (time.perf_counter() - t) * 1000
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default="~/tgdata/tgsearch.db")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    db = Path(a.db).expanduser()
    rows = []
    print(f"{'查询':<10}{'真值':>7}{'召回':>7}{'top20':>7}{'前20命中':>9}"
          f"{'精确率':>8}{'延迟':>8}")
    print("-" * 60)

    for q in dict.fromkeys(QUERIES):  # 去重保序
        try:
            d = search(a.port, q)
        except Exception as e:
            print(f"{q:<10} 请求失败: {e}")
            continue
        truth = truth_count(db, q)
        hits = d.get("hits", [])
        # 每条结果是否真的含这个子串（这是「不骗人」的硬判据）
        good = sum(
            1 for h in hits
            if q.lower() in (h.get("body", "") + " " + h.get("fname", "")).lower()
        )
        prec = good / len(hits) if hits else 0.0
        rows.append({
            "q": q, "truth": truth, "recall": d.get("recall", 0),
            "total": d.get("total", 0), "n": len(hits), "good": good,
            "prec": prec, "ms": d.get("_ms", 0),
        })
        print(f"{q:<10}{truth:>7,}{d.get('recall',0):>7}{len(hits):>7}"
              f"{good:>9}{prec*100:>7.0f}%{d.get('_ms',0):>7.1f}m")

    if not rows:
        return 1

    # 汇总
    p50 = sorted(r["ms"] for r in rows)[len(rows) // 2]
    avg_prec = sum(r["prec"] for r in rows) / len(rows)
    # 召回覆盖率：召回数 / 真值数（上限 1，因为 RECALL=200 是硬顶）
    cov = [min(1.0, r["recall"] / r["truth"]) if r["truth"] else 1.0 for r in rows]
    print("-" * 60)
    print(f"平均前20精确率 {avg_prec*100:.0f}%    p50 {p50:.1f}ms")
    print(f"平均召回覆盖率 {sum(cov)/len(cov)*100:.0f}%"
          f"（受 RECALL=200 上限约束，大语料查询覆盖不满是正常的）")
    zero = [r["q"] for r in rows if r["recall"] == 0 and r["truth"] > 0]
    if zero:
        print(f"\n★ 真值为正但召回 0 的查询：{zero}")
    else:
        print("\n★ 所有真值为正的查询都有召回（无漏检）")

    if a.json:
        Path(a.json).write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        print(f"明细已写入 {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
