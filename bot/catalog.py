"""丰富的索引表：把 tgmirror 的 JSON 摊平成可筛选、可排序、可统计的列。

为什么要多这一层（不是重复劳动）：
  Tantivy 擅长「文本相关度」，不擅长「按大小/时间/类型筛选 + 聚合统计」。
  极搜类 bot 的真实用法是「搜游戏 + 只要 APK + 大于 10MB + 近半年」，
  这类条件在 Tantivy 里要做 range query + 自己合并，在 SQLite 里是一行 SQL。

设计：一个库 catalog.db，三张表
  messages   一条消息一行，全部可筛选字段摊平 + 冗余一份可搜文本
  tags       标签/哈希标签，多对多，支持「同标签找相似」
  terms      词频统计（文档频 df），用于 IDF —— 这是排序准确性的基础

索引策略（对齐 SQLite 最佳实践）：
  · (channel, id) 主键，天然按频道聚集
  · kind / mime_class / size / date_ts 各建单列索引，供筛选
  · 全文可搜文本冗余存一份 plain，让 LIKE 兜底（Tantivy 挂了也能用）
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

import tokens

SCHEMA_VERSION = 1

MIME_CLASS = [
    (re.compile(r"^video/"), "video"),
    (re.compile(r"^audio/"), "audio"),
    (re.compile(r"^image/"), "image"),
    (re.compile(r"^text/"), "text"),
    (re.compile(r"application/(pdf|msword|epub)"), "doc"),
    (re.compile(r"(zip|rar|7z|tar|gzip|xz)"), "archive"),
    (re.compile(r"(android|apk)"), "apk"),
    (re.compile(r"(exe|msi|dmg|deb|rpm)"), "binary"),
]

_EXT_CLASS = {
    ".apk": "apk", ".xapk": "apk", ".apks": "apk", ".ipa": "apk",
    ".zip": "archive", ".rar": "archive", ".7z": "archive",
    ".tar": "archive", ".gz": "archive", ".xz": "archive", ".zst": "archive",
    ".mp4": "video", ".mkv": "video", ".avi": "video", ".mov": "video",
    ".webm": "video", ".flv": "video", ".ts": "video",
    ".mp3": "audio", ".flac": "audio", ".wav": "audio", ".m4a": "audio",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image",
    ".pdf": "doc", ".epub": "doc", ".mobi": "doc", ".azw3": "doc",
    ".txt": "doc", ".doc": "doc", ".docx": "doc",
    ".exe": "binary", ".msi": "binary", ".dmg": "binary", ".deb": "binary",
    ".so": "binary", ".bin": "binary",
}

_SCHEMA = f"""
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  channel     TEXT    NOT NULL,
  id          INTEGER NOT NULL,
  date_ts     INTEGER,
  text        TEXT    NOT NULL DEFAULT '',
  file_name   TEXT    NOT NULL DEFAULT '',
  ext         TEXT    NOT NULL DEFAULT '',
  size        INTEGER,
  mime        TEXT    NOT NULL DEFAULT '',
  mime_class  TEXT    NOT NULL DEFAULT 'other',
  media       TEXT    NOT NULL DEFAULT '',
  duration    INTEGER,
  width       INTEGER,
  height      INTEGER,
  views       INTEGER,
  forwards    INTEGER,
  reactions   INTEGER,
  has_link    INTEGER NOT NULL DEFAULT 0,
  has_file    INTEGER NOT NULL DEFAULT 0,
  is_service  INTEGER NOT NULL DEFAULT 0,
  is_forward  INTEGER NOT NULL DEFAULT 0,
  grouped_id  INTEGER,
  topic_id    INTEGER,
  author      TEXT    NOT NULL DEFAULT '',
  lang        TEXT    NOT NULL DEFAULT '',
  txt_len     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (channel, id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS i_kind     ON messages(mime_class, size DESC);
CREATE INDEX IF NOT EXISTS i_size     ON messages(size DESC)    WHERE size > 0;
CREATE INDEX IF NOT EXISTS i_date     ON messages(date_ts DESC);
CREATE INDEX IF NOT EXISTS i_views    ON messages(views DESC)   WHERE views > 0;
CREATE INDEX IF NOT EXISTS i_ext      ON messages(ext, size DESC);
CREATE INDEX IF NOT EXISTS i_hasfile  ON messages(has_file, date_ts DESC);
CREATE INDEX IF NOT EXISTS i_channel  ON messages(channel, date_ts DESC);

CREATE TABLE IF NOT EXISTS tags (
  channel TEXT    NOT NULL,
  id      INTEGER NOT NULL,
  tag     TEXT    NOT NULL,
  PRIMARY KEY (channel, id, tag)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS i_tag ON tags(tag, channel, id);

CREATE TABLE IF NOT EXISTS channels (
  cid       TEXT PRIMARY KEY,
  title     TEXT NOT NULL DEFAULT '',
  username  TEXT NOT NULL DEFAULT '',
  kind      TEXT NOT NULL DEFAULT '',
  n_msgs    INTEGER NOT NULL DEFAULT 0,
  n_files   INTEGER NOT NULL DEFAULT 0,
  bytes     INTEGER NOT NULL DEFAULT 0,
  first_ts  INTEGER,
  last_ts   INTEGER,
  indexed_at INTEGER
);

CREATE TABLE IF NOT EXISTS terms (
  term TEXT PRIMARY KEY,
  df   INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
"""


def classify(mime: str, fname: str) -> tuple[str, str]:
    """返回 (扩展名, 类别)。类别用于「只看 APK」这类筛选。"""
    ext = ""
    if fname:
        i = fname.rfind(".")
        if 0 <= i < len(fname) - 1 and len(fname) - i <= 12:
            ext = fname[i:].lower()
    if ext in _EXT_CLASS:
        return ext, _EXT_CLASS[ext]
    if mime:
        low = mime.lower()
        for pat, cls in MIME_CLASS:
            if pat.search(low):
                return ext, cls
    return ext, "other"


def detect_lang(text: str) -> str:
    """极简语言判定：够用即可，不引入 fasttext。"""
    if not text:
        return ""
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    total = cjk + latin
    if not total:
        return "other"
    if cjk / total > 0.3:
        return "zh"
    return "en"


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _ts(v: Any) -> int | None:
    """ISO8601 → epoch 秒。tgmirror 存的是带时区的字符串。"""
    if not v:
        return None
    try:
        from datetime import datetime
        s = str(v).replace("Z", "+00:00")
        return int(datetime.fromisoformat(s).timestamp())
    except (ValueError, TypeError, OSError):
        return None


def norm_tags(d: dict[str, Any]) -> list[str]:
    """收集 hashtags + 从正文抽 #标签，统一小写去 #。"""
    out: set[str] = set()
    for t in (d.get("hashtags") or []):
        s = str(t).strip().lstrip("#").lower()
        if s:
            out.add(s)
    for m in re.finditer(r"#([^\s#，。、]{1,24})", d.get("text") or ""):
        out.add(m.group(1).lower())
    return sorted(out)


ROWS_SQL = """
INSERT OR REPLACE INTO messages (
  channel, id, date_ts, text, file_name, ext, size, mime, mime_class,
  media, duration, width, height, views, forwards, reactions,
  has_link, has_file, is_service, is_forward, grouped_id, topic_id,
  author, lang, txt_len
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def iter_rows(channel: str, db: Path) -> Iterator[tuple]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for (raw,) in conn.execute("SELECT data FROM messages ORDER BY id"):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            text = d.get("text") or ""
            fname = d.get("file_name") or ""
            mime = d.get("mime") or ""
            ext, cls = classify(mime, fname)
            size = _int(d.get("size"))
            yield (
                channel, _int(d["id"]) or 0, _ts(d.get("date")),
                text, fname, ext, size, mime, cls,
                (d.get("media") or ""), _int(d.get("duration")),
                _int(d.get("width")), _int(d.get("height")),
                _int(d.get("views")), _int(d.get("forwards")),
                _int(d.get("reactions")),
                1 if (d.get("link_domains") or d.get("own_links")) else 0,
                1 if (size or fname) else 0,
                1 if d.get("is_service") else 0,
                1 if d.get("is_forward") else 0,
                _int(d.get("grouped_id")), _int(d.get("topic_id")),
                (d.get("post_author") or ""), detect_lang(text),
                len(text),
            )
    finally:
        conn.close()


def iter_tags(channel: str, db: Path) -> Iterator[tuple[str, int, str]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        for (raw,) in conn.execute("SELECT data FROM messages ORDER BY id"):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            mid = _int(d.get("id")) or 0
            for t in norm_tags(d):
                yield (channel, mid, t)
    finally:
        conn.close()


def build(catalog: Path, index_dir: Path, *, rebuild: bool = False) -> dict:
    """从 tgmirror 的 *_db 全量灌进 catalog.db。"""
    if rebuild and catalog.exists():
        catalog.unlink()
    for suf in ("-wal", "-shm"):
        p = Path(str(catalog) + suf)
        if rebuild and p.exists():
            p.unlink()

    conn = sqlite3.connect(catalog)
    conn.executescript(_SCHEMA)
    conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('version', ?)",
                 (str(SCHEMA_VERSION),))

    pat = re.compile(r"^(-?\d+)\.db$")
    dbs = []
    for p in sorted(index_dir.glob("*.db")):
        m = pat.match(p.name)
        if m:
            dbs.append((m.group(1), p))

    t0 = time.time()
    total = 0
    for cid, db in dbs:
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = src.execute(
                "SELECT value FROM meta WHERE key='source'").fetchone()
        finally:
            src.close()
        meta = {}
        if row and row[0]:
            try:
                meta = json.loads(row[0])
            except ValueError:
                pass

        conn.execute("DELETE FROM messages WHERE channel=?", (cid,))
        conn.execute("DELETE FROM tags WHERE channel=?", (cid,))
        n = 0
        for r in iter_rows(cid, db):
            conn.execute(ROWS_SQL, r)
            n += 1
        conn.executemany(
            "INSERT OR IGNORE INTO tags VALUES (?,?,?)", iter_tags(cid, db))

        agg = conn.execute(
            "SELECT count(*), sum(has_file), coalesce(sum(size),0), "
            "min(date_ts), max(date_ts) FROM messages WHERE channel=?",
            (cid,)).fetchone()
        conn.execute(
            "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, meta.get("title") or cid, meta.get("username") or "",
             meta.get("kind") or "", agg[0] or 0, agg[1] or 0, agg[2] or 0,
             agg[3], agg[4], int(time.time())))
        conn.commit()
        total += n
        print(f"  {cid} [{meta.get('title') or '?'}] {n:,} 条")

    # 词频（df）：给 IDF 用，也是「热门词」统计
    print("  统计词频 df…")
    _build_terms(conn, dbs)
    conn.commit()
    conn.execute("PRAGMA optimize")

    dt = time.time() - t0
    size = catalog.stat().st_size
    return {"messages": total, "secs": dt, "bytes": size, "channels": len(dbs)}


def _build_terms(conn: sqlite3.Connection, dbs: list[tuple[str, Path]]) -> None:
    """doc frequency：多少条消息包含该词。IDF 的基础。"""
    conn.execute("DELETE FROM terms")
    df: Counter[str] = Counter()
    for cid, db in dbs:
        r = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for (raw,) in r.execute("SELECT data FROM messages"):
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                blob = (d.get("text") or "") + " " + (d.get("file_name") or "")
                for t in set(tokens.terms(blob)):
                    df[t] += 1
        finally:
            r.close()
    conn.executemany("INSERT INTO terms(term, df) VALUES (?,?)",
                     df.most_common())
    print(f"  词表 {len(df):,} 个")


def idf(conn: sqlite3.Connection, term: str, n_docs: int) -> float:
    """BM25 里的 IDF；查不到就用最大 df 兜底（极罕见词）。"""
    row = conn.execute("SELECT df FROM terms WHERE term=?", (term,)).fetchone()
    df = row[0] if row else 0
    return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="构建丰富的元数据索引表")
    base = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
    ap.add_argument("--db", default=str(base / "index" / "catalog.db"))
    ap.add_argument("--index-dir", default=str(base / "index"))
    ap.add_argument("--rebuild", action="store_true")
    a = ap.parse_args()
    r = build(Path(a.db), Path(a.index_dir), rebuild=a.rebuild)
    print(f"\n完成 {r['messages']:,} 条  {r['secs']:.1f}s  "
          f"{r['bytes']/2**20:.1f} MiB  {r['channels']} 频道")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
