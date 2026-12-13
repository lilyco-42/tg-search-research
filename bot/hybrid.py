"""混合检索：Tantivy 召回候选 → Ranker 精排。

为什么要两段式：
  Tantivy 的 BM25 只看词频，不知道「这条是 APK、那个频道更权威、这个文件太小」。
  两段式是工业标准做法（召回 + 精排），Google 当年也是先检索再排序。

流程：
  1. Tantivy 取 top-K 候选（K=200，宽召回，便宜）
  2. catalog.db 批量补齐元数据（一次 SQL，不做 N+1 查询）
  3. Ranker 打分，融合 7 个信号
  4. 按下发数量截断
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import tokens
from ranker import Ranker, ScoreParts, detect_intent
from search_core import Searcher


@dataclass
class Result:
    channel: str
    msg_id: int
    title: str
    body: str
    fname: str
    size: int | None
    mime: str
    mime_class: str
    date_ts: int | None
    score: float
    parts: ScoreParts
    channel_title: str = ""
    channel_username: str = ""
    tags: list[str] = field(default_factory=list)

    @property
    def link(self) -> str:
        if self.channel_username:
            return f"https://t.me/{self.channel_username}/{self.msg_id}"
        cid = self.channel
        body = cid[4:] if cid.startswith("-100") else cid
        return f"https://t.me/c/{body}/{self.msg_id}"

    @property
    def human_size(self) -> str:
        n = self.size or 0
        if n <= 0:
            return ""
        v = float(n)
        for unit in ("B", "KiB", "MiB", "GiB"):
            if v < 1024:
                return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
            v /= 1024
        return f"{v:.1f} TiB"


QUERY = """
SELECT m.channel, m.id, m.date_ts, m.text, m.file_name, m.ext, m.size,
       m.mime, m.mime_class, m.views, m.forwards, m.reactions,
       (SELECT group_concat(tag, ',') FROM tags t
         WHERE t.channel=m.channel AND t.id=m.id) AS taglist,
       m.txt_len
FROM messages m
WHERE (m.channel, m.id) IN (%s)
"""


class HybridSearch:
    def __init__(self, tantivy_paths: list[Path | str],
                 catalog: Path | str) -> None:
        self.searcher = Searcher.open_many(tantivy_paths)
        self.conn = sqlite3.connect(str(catalog), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.ranker = Ranker(self.conn)
        self._meta = self._load_meta()

    def _load_meta(self) -> dict[str, tuple[str, str]]:
        out = {}
        for r in self.conn.execute("SELECT cid, title, username FROM channels"):
            out[r[0]] = (r[1], r[2])
        return out

    def search(self, query: str, *, limit: int = 10,
               recall: int = 200) -> tuple[list[Result], dict[str, Any]]:
        t0 = time.perf_counter()
        # 早退也必须返回与正常路径**同构**的 meta。
        # 之前这里只有 recall/ms，导致零结果查询在调用方 meta["kept"] 抛 KeyError
        # ——「搜不到」是正常业务，不该 500。
        _zero = {"recall": 0, "enriched": 0, "kept": 0, "deduped": 0,
                 "intent": "", "q_terms": []}
        if not query.strip():
            return [], dict(_zero, ms=0.0)

        # ---- 1. 宽召回 ----
        raw = self.searcher.search(query, limit=recall)
        if not raw:
            return [], dict(_zero, ms=(time.perf_counter() - t0) * 1000)

        # ---- 2. 一次 SQL 批量补元数据（避免 N+1） ----
        pairs = []
        idx_of: dict[tuple[str, int], int] = {}
        for r in raw:
            cid = Path(r["channel_index"]).name.removesuffix(".tantivy")
            mid = r["id"]
            idx_of[(cid, mid)] = len(pairs)
            pairs.append((cid, mid))

        placeholders = ",".join("(?,?)" for _ in pairs)
        flat: list[Any] = []
        for cid, mid in pairs:
            flat.extend((cid, mid))

        rows: dict[int, sqlite3.Row] = {}
        for row in self.conn.execute(QUERY % placeholders, flat):
            key = (row["channel"], row["id"])
            if key in idx_of:
                rows[idx_of[key]] = row

        # ---- 3. 精排 ----
        q_terms = tokens.terms(query)
        intent = detect_intent(query)
        now = datetime.now(timezone.utc).timestamp()

        scored: list[Result] = []
        for i, row in rows.items():
            parts = self.ranker.score_row(row, q_terms, query, intent, now)
            cid = row["channel"]
            title, uname = self._meta.get(cid, (cid, ""))
            tags = (row["taglist"].split(",") if row["taglist"] else [])
            scored.append(Result(
                channel=cid, msg_id=row["id"],
                title=_clean(row["text"] or row["file_name"] or ""),
                body=row["text"] or "", fname=row["file_name"] or "",
                size=row["size"], mime=row["mime"] or "",
                mime_class=row["mime_class"], date_ts=row["date_ts"],
                score=parts.total, parts=parts,
                channel_title=title, channel_username=uname, tags=tags))

        scored.sort(key=lambda x: -x.score)
        before = len(scored)
        scored = _dedupe(scored)
        kept_before_cut = len(scored)
        scored = _cut_tail(scored)
        meta = {
            "recall": len(raw), "enriched": before, "kept": len(scored),
            "deduped": kept_before_cut,
            "ms": (time.perf_counter() - t0) * 1000,
            "intent": intent, "q_terms": q_terms,
        }
        return scored[:limit], meta


def _clean(s: str, width: int = 90) -> str:
    import re
    t = re.sub(r"\s+", " ", s or "").strip()
    return t[:width] + ("…" if len(t) > width else "")


def _dedupe(items: list[Result]) -> list[Result]:
    """同一文件在多个消息/频道重复出现时只留最高分那条。

    实测语料里「台湾.apk」「全球.apk」这类在群里被反复转发，
    不去重会让前 10 条全是同一个文件的不同副本，用户体验极差。

    去重键选 (规范化文件名, 大小)：文件名相同但大小不同 = 不同版本，要保留。
    """
    seen: set[tuple[str, int]] = set()
    out: list[Result] = []
    for r in items:
        name = (r.fname or r.title or "").strip().lower()
        name = re.sub(r"\s+", "", name)
        key = (name, r.size or 0)
        if name and key in seen:
            continue
        if name:
            seen.add(key)
        out.append(r)
    return out


# 相对分数截断：低于首条这个比例的尾巴视为 ngram 误命中
TAIL_CUT = 0.15
TAIL_MIN_KEEP = 3      # 至少留这么多，防高阈值查询被切空


def _cut_tail(items: list[Result]) -> list[Result]:
    """切掉分数远低于首条的尾部结果。

    为什么需要：ngram 召回必然把「1.2.3」和「1.34.12.2」当成相似（共享数字/点片段）。
    这是 ngram 的固有代价，召回不能改（改了会丢召回），只能靠分数分布把尾巴切掉。

    实测分数分布（1.2.3）：
      真命中 17.98 / 15.64 / 15.46  … 断崖 …  误命中 1.12 / 0.59
    取 15% 截断刚好只留 3 条真命中；而「pubg 破解」这类正常查询尾部还在 26%，
    不会被误杀。语料越杂这个比例越稳，因为它看的是**相对**分布而非绝对值。
    """
    if len(items) <= TAIL_MIN_KEEP:
        return items
    top = items[0].score
    if top <= 0:
        return items[:TAIL_MIN_KEEP]
    floor = top * TAIL_CUT
    out = [r for r in items if r.score >= floor]
    return out if len(out) >= TAIL_MIN_KEEP else items[:TAIL_MIN_KEEP]
