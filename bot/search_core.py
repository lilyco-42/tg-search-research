"""Tantivy 搜索核心：中文 1/2-gram，查询侧与索引侧同款切分。

这个模块只做三件事：建索引、增量更新、查询。
所有部署/机器人逻辑都在别处，方便单测和复用。

设计依据（见 tg-search-research 实测）：
  - 索引侧 ngram(1,2) + lowercase  → 中文 2 字词、单字、ASCII 子串全命中
  - 查询侧必须切出同款 1/2-gram 并 AND，否则 apk/mod/单字全为 0
  - 排序用 Tantivy 默认 BM25（WAND 剪枝，比 FTS5 快 7-80 倍）
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Iterable

import tantivy
from tantivy import (Document, Filter, Index, Query, SchemaBuilder,
                     TextAnalyzerBuilder, Tokenizer)

CJK = "\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff"
# 一个「词」有两种：连续 CJK，或连续 ASCII 字母数字加 _.-/
_RUN = re.compile(rf"[{CJK}]+|[A-Za-z0-9_.\-/]+")

INDEX_VERSION = 1


def runs(text: str) -> list[str]:
    """把文本切成可索引的 run（CJK 串 / ASCII 串），统一小写。"""
    return [m.group(0).lower() for m in _RUN.finditer(text or "")]


def grams(text: str, lo: int = 1, hi: int = 2) -> list[str]:
    """切 n-gram。索引侧与查询侧必须用同一个函数，否则必然漏召回。"""
    out: list[str] = []
    for run in runs(text):
        n = len(run)
        for g in range(lo, min(hi, n) + 1):
            for i in range(n - g + 1):
                out.append(run[i:i + g])
    return out


def uniq(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _analyzer(lo: int = 1, hi: int = 2):
    return (TextAnalyzerBuilder(
        Tokenizer.ngram(min_gram=lo, max_gram=hi, prefix_only=False))
        .filter(Filter.lowercase())
        .build())


class SearchIndex:
    """一个频道一个索引目录；也可用 open_multi 把多个频道合成一个视图。"""

    F_ID = "id"
    F_CH = "ch"
    F_BODY = "body"
    F_NAME = "fname"

    def __init__(self, index: Index, schema: tantivy.Schema,
                 path: Path | str = "") -> None:
        self._index = index
        self._schema = schema
        self.path = Path(path) if path else Path("")
        self._searcher: tantivy.Searcher | None = None

    # ---------- 建 / 开 ----------

    @classmethod
    def open(cls, path: Path | str, *, create: bool = False) -> "SearchIndex":
        path = Path(path)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        elif not path.is_dir():
            raise FileNotFoundError(f"索引目录不存在: {path}")

        sb = SchemaBuilder()
        sb.add_unsigned_field(cls.F_ID, stored=True, indexed=True, fast=True)
        sb.add_text_field(cls.F_CH, stored=True, tokenizer_name="raw")
        sb.add_text_field(cls.F_BODY, stored=True, tokenizer_name="ng")
        sb.add_text_field(cls.F_NAME, stored=True, tokenizer_name="ng")
        schema = sb.build()

        index = Index(schema, path=str(path), reuse=True)
        index.register_tokenizer("ng", _analyzer())
        return cls(index, schema, path)

    def drop(self) -> None:
        self._index = None  # type: ignore[assignment]
        self._searcher = None

    # ---------- 写 ----------

    def writer(self, heap_mb: int = 50) -> "IndexWriter":
        return IndexWriter(self, self._index.writer(heap_size=heap_mb << 20))

    def reload(self) -> None:
        self._index.reload()
        self._searcher = None

    # ---------- 读 ----------

    @property
    def searcher(self) -> tantivy.Searcher:
        if self._searcher is None:
            self._searcher = self._index.searcher()
        return self._searcher

    def count(self) -> int:
        return self.searcher.num_docs

    def docs(self, limit: int = 10) -> list[dict[str, Any]]:
        """取全部文档（重排/导出用），不排序，走 insertion order 会乱，仅供调试。"""
        out = []
        for _score, addr in self.searcher.search(
                Query.all_query(), limit, count=False).hits:
            out.append(self._as_dict(addr))
        return out


class IndexWriter:
    """一次 build/rebuild 的写句柄，自动 commit + reload。"""

    def __init__(self, owner: SearchIndex, writer) -> None:
        self._owner = owner
        self._w = writer
        self._n = 0

    def add(self, *, doc_id: int, channel: str, body: str, fname: str) -> None:
        d = Document()
        d.add_unsigned("id", int(doc_id))
        d.add_text("ch", channel or "")
        d.add_text("body", body or "")
        d.add_text("fname", fname or "")
        self._w.add_document(d)
        self._n += 1

    def commit(self) -> int:
        self._w.commit()
        self._owner.reload()
        return self._n

    def __enter__(self) -> "IndexWriter":
        return self

    def __exit__(self, *exc) -> None:
        if not any(exc):
            self.commit()


class Searcher:
    """查询层：对（可能多个）索引做同款 gram 切分 + BM25 排序。"""

    def __init__(self, indexes: list[SearchIndex]) -> None:
        if not indexes:
            raise ValueError("至少需要一个索引")
        self._indexes = indexes

    @classmethod
    def open_many(cls, paths: Iterable[Path | str]) -> "Searcher":
        return cls([SearchIndex.open(p) for p in paths])

    def search(self, text: str, *, limit: int = 10) -> list[dict[str, Any]]:
        parts = uniq(grams(text))
        if not parts:
            return []

        out: list[dict[str, Any]] = []
        for ix in self._indexes:
            q = self._build(ix._schema, parts)
            res = ix.searcher.search(q, limit, count=False)
            for score, addr in res.hits:
                d = ix._as_dict(addr)
                d["score"] = round(float(score), 4)
                d["channel_index"] = str(ix.path)
                out.append(d)

        out.sort(key=lambda x: -x["score"])
        return out[:limit]

    @staticmethod
    def _build(schema: tantivy.Schema, parts: list[str]) -> Query:
        """body 与 fname 都要命中全部 gram，然后 Should 并起来。"""
        occ = tantivy.Occur
        body = Query.boolean_query(
            [(occ.Must, Query.term_query(schema, "body", p)) for p in parts])
        name = Query.boolean_query(
            [(occ.Must, Query.term_query(schema, "fname", p)) for p in parts])
        return Query.boolean_query([(occ.Should, body), (occ.Should, name)])


def _as_dict(self: SearchIndex, addr) -> dict[str, Any]:
    d = self.searcher.doc(addr)
    try:
        obj = d.to_dict()
    except Exception:
        obj = {}

    def one(k, default=None):
        v = obj.get(k)
        if v is None:
            try:
                v = d.get_first(k)
            except Exception:
                return default
        if isinstance(v, list):
            return v[0] if v else default
        return v if v is not None else default

    return {
        "id": one("id", 0) or 0,
        "ch": one("ch", "") or "",
        "body": one("body", "") or "",
        "fname": one("fname", "") or "",
    }


SearchIndex._as_dict = _as_dict  # type: ignore[attr-defined]
