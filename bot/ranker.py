"""排序器：BM25 + 字段加权 + ChannelRank + Freshness + FileQuality。

设计原则（见 docs/06）：
  1. 每个信号都必须是**可解释**的，能说清为什么加分
  2. 不做 Learning to Rank —— 没有人工标注，上了就是瞎调
  3. 不假装 PageRank —— ChannelRank 只是结构类比，文档里写清楚

BM25 用 Lucene 默认 k1=1.2, b=0.75。理由：1.5 万条语料自调参数的收益
小于噪声，Lucene 默认值在海量真实语料上验证过。
"""

from __future__ import annotations

import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

import tokens

# ---------- 权重（改这里就能调参，每个都有理由） ----------

WEIGHTS = {
    "bm25_text": 1.0,    # 正文 BM25 基线
    "bm25_fname": 0.8,   # 文件名命中加权。原本设 2.0 导致纯 "x.apk" 占位把结果全挤掉；
                         # 现在靠 IDF 区分（.apk 这种高 df 词自然低分），不靠硬倍增
    "exact": 4.0,        # 原文完整子串命中。ngram 召回的代价是「1.2.3」会把
                         # 「1.34.12.2」也捞上来（共享数字片段），必须靠原文精确匹配压回去
    "tag": 1.5,          # 标签精确命中：#pubg 比正文里出现 pubg 更强
    "rank": 0.35,        # 频道权威度：防止小频道刷屏
    "fresh": 0.6,        # 新鲜度：资源站大多数查询不敏感，权重放低
    "pop": 0.2,          # 热度：views/forwards/reactions
    "qual": 0.3,         # 文件质量：可安装、非碎片
    "len_penalty": 0.8,  # 极短文本降权（噪声帖）
}

K1 = 1.2   # BM25 词频饱和
B = 0.75   # BM25 长度归一化

# 查询意图 → 时间半衰期（天）。Google 的 QDF 洞察：不是所有查询都要新结果。
INTENT_HALF_LIFE = {
    "news": 30.0,
    "resource": 365.0,
    "tutorial": 1095.0,
}
_NEWS_RE = re.compile(
    r"更新|新版|最新|发布|上线|公告|补丁|版本|update|latest|release|patch",
    re.I)
_TUTORIAL_RE = re.compile(
    r"教程|怎么|如何|方法|指南|安装|配置|入门|tutorial|guide|how\s*to", re.I)


@dataclass
class ScoreParts:
    """拆开的打分明细，便于调试和解释（也是单测的抓手）。"""

    bm25_text: float = 0.0
    bm25_fname: float = 0.0
    exact: float = 0.0
    tag: float = 0.0
    rank: float = 0.0
    fresh: float = 0.0
    pop: float = 0.0
    qual: float = 0.0
    len_penalty: float = 0.0

    @property
    def total(self) -> float:
        return sum(getattr(self, k) for k in WEIGHTS)


def detect_intent(query: str) -> str:
    if _TUTORIAL_RE.search(query):
        return "tutorial"
    if _NEWS_RE.search(query):
        return "news"
    return "resource"


class Ranker:
    """把 catalog.db 里的行打分排序。所有信号都可解释。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.n_docs = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        self.avg_len = conn.execute(
            "SELECT coalesce(avg(txt_len),1) FROM messages").fetchone()[0] or 1.0
        self._df: dict[str, int] = {}
        for t, df in conn.execute("SELECT term, df FROM terms"):
            self._df[t] = df
        self._rank = self._channel_rank()

    # ---------- 信号 1：IDF ----------

    def idf(self, term: str) -> float:
        """BM25 的 IDF。未登录词给最高分（罕见即重要），但设上限防爆。"""
        df = self._df.get(term, 0)
        if df == 0:
            return math.log(1.0 + self.n_docs / 0.5) * 0.5  # 减半，避免噪声词刷高分
        return math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))

    def bm25(self, doc_text: str, doc_len: int, q_terms: list[str]) -> float:
        """标准 BM25。用命中词数近似 tf（没有逐词计数，够用且快）。"""
        if not q_terms:
            return 0.0
        length_norm = 1.0 - B + B * (doc_len / self.avg_len)
        s = 0.0
        low = doc_text.lower()
        for t in q_terms:
            if t not in low:
                continue
            tf = low.count(t)
            s += self.idf(t) * (tf * (K1 + 1)) / (tf + K1 * length_norm)
        return s

    # ---------- 信号 2：ChannelRank（PageRank 的结构类比） ----------

    def _channel_rank(self) -> dict[str, float]:
        """
        ChannelRank(c) = log2(1 + avg_forwards) * log2(1 + n_msgs/1000)

        与 PageRank 的关系：都遵循「被引用越多越权威」，
        但不是迭代求解的特征向量。别把它说成 PageRank。

        归一化用 **log1p 的相对刻度**，不是 min-max：语料里频道质量差异极大
        （平均转发 56 次 vs 0.03 次），min-max 会把小频道压成 0，
        等于「小频道永远不出结果」，那是 bug 不是排序。
        """
        raw: dict[str, float] = {}
        for cid, n, fwd in self.conn.execute(
                "SELECT channel, count(*), coalesce(sum(forwards),0) "
                "FROM messages GROUP BY channel"):
            avg = (fwd / n) if n else 0.0
            raw[cid] = math.log2(1.0 + avg) * math.log2(1.0 + n / 1000.0)

        if not raw:
            return {}
        # 用 log1p 压缩后再归一，保证「有转发」的频道都能拿到 0.2~1.0 的分数
        comp = {k: math.log1p(v) for k, v in raw.items()}
        mx = max(comp.values()) or 1.0
        return {k: 0.2 + 0.8 * (v / mx) for k, v in comp.items()}

    # ---------- 信号 3：Freshness ----------

    def freshness(self, date_ts: int | None, intent: str,
                  now: float | None = None) -> float:
        """
        0.5 ** (age_days / half_life)

        按查询意图分档，这是 Google QDF 的核心洞察：
        搜「最新版本」该给新内容，搜「教程」不该。
        """
        if not date_ts:
            return 0.0
        now = now or datetime.now(timezone.utc).timestamp()
        age_days = max(0.0, (now - date_ts) / 86400.0)
        hl = INTENT_HALF_LIFE.get(intent, INTENT_HALF_LIFE["resource"])
        return 0.5 ** (age_days / hl)

    # ---------- 信号 4：Popularity ----------

    @staticmethod
    def popularity(views: int | None, forwards: int | None,
                   reactions: int | None) -> float:
        """log 压缩，防单条爆款压制全部。"""
        v = math.log2(1 + (views or 0))
        f = math.log2(1 + (forwards or 0)) * 1.5
        r = math.log2(1 + (reactions or 0)) * 1.2
        return min(1.0, (v + f + r) / 30.0)

    # ---------- 信号 5：FileQuality ----------

    @staticmethod
    def file_quality(mime_class: str, size: int | None, mime: str,
                     fname: str) -> float:
        """
        资源搜索特有：可安装/可解压 > 未知类型；太小多半是坏文件。
        这不是 Google 的东西，是极搜类场景的必需品。
        """
        q = 0.0
        if mime_class in ("apk", "archive", "binary"):
            q += 0.3
        if size and size > 1 << 20:
            q += 0.2
        if mime and "octet-stream" not in mime:
            q += 0.2
        if size is not None and size < 4096:
            q -= 0.5
        low = (fname or "").lower()
        if any(x in low for x in ("测试", "testing", "未完成", "sample", "demo")):
            q -= 0.3
        return max(-0.5, min(1.0, q))

    # ---------- 信号 6：原文精确子串 ----------

    @staticmethod
    def exact_match(text: str, fname: str, query: str) -> float:
        """查询原文（不分词）是否完整出现在正文/文件名里。

        为什么必须有这一项：ngram 召回不可避免会把「1.2.3」和「1.34.12.2」当成相似，
        因为它们共享 1/2/3/./ 这些片段。这是 ngram 的固有代价，不是 bug。
        修法不是改召回（改了会丢召回），而是在排序里给「原文完整命中」高权重，
        把真正含 1.2.3 的压到误命中前面。

        返回 0..1：文件名完整命中 > 正文完整命中。
        """
        q = re.sub(r"\s+", "", (query or "")).strip().lower()
        if not q:
            return 0.0
        name = re.sub(r"\s+", "", (fname or "")).lower()
        body = re.sub(r"\s+", "", (text or "")).lower()
        if q in name:
            return 1.0
        if q in body:
            return 0.7
        return 0.0

    # ---------- 融合 ----------

    def score_row(self, row: sqlite3.Row | tuple, q_terms: list[str],
                  q_raw: str, intent: str, now: float) -> ScoreParts:
        (cid, mid, ts, text, fname, ext, size, mime, mcls, views, fwd,
         reax, tags, txt_len) = row
        p = ScoreParts()

        p.bm25_text = self.bm25(text or "", txt_len or 0, q_terms) * WEIGHTS["bm25_text"]
        p.bm25_fname = (self.bm25(fname or "", len(fname or ""), q_terms)
                        * WEIGHTS["bm25_fname"])
        p.exact = self.exact_match(text or "", fname or "", q_raw) * WEIGHTS["exact"]

        qlow = q_raw.lower()
        if tags and qlow in [t.lower() for t in tags]:
            p.tag = 1.0 * WEIGHTS["tag"]

        p.rank = self._rank.get(cid, 0.0) * WEIGHTS["rank"]
        p.fresh = self.freshness(ts, intent, now) * WEIGHTS["fresh"]
        p.pop = self.popularity(views, fwd, reax) * WEIGHTS["pop"]
        p.qual = self.file_quality(mcls, size, mime or "", fname or "") \
            * WEIGHTS["qual"]

        if (txt_len or 0) < 8 and not fname:
            p.len_penalty = -WEIGHTS["len_penalty"]
        return p
