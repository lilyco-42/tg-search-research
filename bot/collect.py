"""采集账号已加入的全部频道的元数据 → 单一 tgsearch.db。

为什么不用 tgmirror inspect：
  inspect 每次读**整个**频道。实测最大的群 832,174 条，读完要两小时。
  207 个频道全量 = 数天，而且单频道 JSON 落盘 5.1M 条 ≈ 4 GiB。
  这里改成「每个频道只读最新 N 条」，一遍走完，可断点续跑。

产出（板子上 Rust 服务直接消费，不需要 tgmirror）：
  messages   一条消息一行，含正文/文件名/标签/分类/视频描述
  tags       标签多对多
  channels   频道元数据
  terms      词频 df（IDF 用）

分类与标签是重点：
  category  游戏 / 软件 / 视频 / 图片 / 电子书 / 音乐 / 资讯 / 吃瓜 / 其他
  tags      Telegram 原生 hashtag（最可靠）+ 正文里的 #标签 + 关键词词典命中
  视频      caption 原文进 text，另存 duration/width/height，便于「只看视频」

用法：
    python3 collect.py                      # 全部频道，每频道 2000 条
    python3 collect.py --cap 5000           # 每频道 5000 条
    python3 collect.py --only lps999        # 只做某频道（可重复）
    python3 collect.py --list               # 只列频道
    python3 collect.py --skip-existing      # 已有数据的频道跳过（断点续跑）
    python3 collect.py --new-only           # 只采新频道（不重采已有的），配合 --cap
    python3 collect.py --only arknightsmod --cap 3000 --proxy socks5://127.0.0.1:7897
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

# ---------- 凭据与会话 ----------

def _cred(name: str) -> str:
    for p in (Path(f"~/.config/tgmirror/{name}").expanduser(),
              Path(os.environ.get(f"TGMIRROR_{name.upper()}_FILE", "/nonexistent"))):
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            pass
    return os.environ.get(f"TGMIRROR_{name.upper()}", "").strip()


def parse_proxy(url: str | None):
    """socks5://127.0.0.1:7897 → Telethon proxy tuple；空串返回 None（直连）。"""
    if not url:
        return None
    u = urlparse(url)
    if u.scheme not in ("socks5", "socks4", "http"):
        raise SystemExit(f"不支持的代理协议：{url}")
    return (u.scheme, u.hostname, u.port or (1080 if u.scheme.startswith("socks") else 8080))


def _session_copy() -> Path:
    src = Path("~/.local/share/tgmirror/sessions/default.session").expanduser()
    if not src.is_file():
        raise SystemExit(f"找不到 session：{src}")
    tmp = Path(tempfile.mkdtemp(prefix="tgcollect-")) / "ro.session"
    shutil.copyfile(src, tmp)
    return tmp


# ---------- 分类 ----------

_CAT_RULES: list[tuple[str, re.Pattern]] = [
    # 顺序即优先级：越具体的越靠前
    ("game", re.compile(
        r"apk|游戏|手游|mod|破解版|汉化|作弊|rpg|galgame|里番游戏|安卓游戏|"
        r"版本号|v\d+\.\d+|无限|内购|修改器", re.I)),
    ("video", re.compile(
        r"视频|视频下载|影视|电影|剧集|动漫|里番|番剧|合集|字幕|4k|1080p|"
        r"mp4|mkv|avi|录制|直播回放", re.I)),
    ("image", re.compile(
        r"写真|图集|图片|套图|cosplay|cos|摄影|壁纸|原图|构图|photo|"
        r"jpg|png|图包|无码", re.I)),
    ("ebook", re.compile(
        r"漫画|本子|小说|电子书|epub|pdf|mobi|txt下载|同人志|画集|设定集", re.I)),
    ("music", re.compile(
        r"音乐|歌曲|无损|flac|mp3|专辑|ost|音频|配音|asmr|音声", re.I)),
    ("software", re.compile(
        r"软件|工具|破解|vpn|节点|订阅|clash|v2ray|机场|加速器|下载器|"
        r"windows|macos|pc端|安装包|exe|绿色版", re.I)),
    ("news", re.compile(
        r"新闻|资讯|快讯|报道|公告|财经|科技|发布会|头条|早报|晚报", re.I)),
    ("chat", re.compile(
        r"吃瓜|曝光|黑料|八卦|猎奇|爆料|热搜|群聊|讨论|闲聊|投稿", re.I)),
]
_ADULT = re.compile(
    r"nsfw|r18|18\+|涩|色|黄|成人|里番|露出|裸|性|福利|porn|hentai|"
    r"onlyfans|约炮|反差|资源群", re.I)


def classify(text: str, fname: str, mime_class: str, channel: str) -> str:
    """给每条消息一个 category。

    优先级：文件类型（最硬）> 标题关键词 > 频道名（最软）。
    文件类型是客观事实，比任何关键词都准：一个 .apk 就是游戏/软件，
    正文写什么都不改变它的可安装属性。
    """
    if mime_class == "apk":
        # apk 再分游戏/软件：靠标题
        blob = f"{fname} {text}"
        if re.search(r"游戏|手游|rpg|galgame|mod|汉化|作弊|内购|安卓游戏", blob, re.I):
            return "game"
        return "software"
    # 媒体类型是**载体**，不是**内容**。资源频道最常见的形态是
    # 「一张游戏截图 + 一大段游戏介绍」——把它判成 image 会让 67% 的语料
    # 挤进同一个桶，分类筛选形同失效。
    #
    # 所以先看正文/文件名里有没有强语义信号；有就用语义，没有才回落到载体。
    if mime_class in ("video", "image", "audio", "doc"):
        blob = f"{text} {fname}"
        # 强信号：明确在讲一个可安装/可下载的东西
        strong_game = re.search(
            r"游戏|手游|rpg|slg|galgame|adv|拔作|黄油|汉化版|安卓|pc端|"
            r"版本\s*v?\d|更新履历|修复|内购|破解版", blob, re.I)
        strong_video = re.search(
            r"视频|影视|电影|剧集|番剧|动漫|字幕|4k|1080p|合集", blob, re.I)
        strong_doc = re.search(r"漫画|本子|小说|电子书|epub|pdf|同人志", blob, re.I)
        strong_music = re.search(r"音乐|歌曲|无损|flac|ost|音声|asmr", blob, re.I)

        if mime_class == "image":
            # 图片承载力最强，语义优先级最高
            if strong_doc:
                return "ebook"
            if strong_music:
                return "music"
            if strong_game:
                cat = "game"
                if _ADULT.search(blob):
                    return "game_adult"
                return cat
            if strong_video and len(text or "") > 60:
                return "video"
        elif mime_class == "video":
            if strong_game:
                return "game_adult" if _ADULT.search(blob) else "game"
            if strong_doc:
                return "ebook"
        elif mime_class == "audio":
            return "music"
        elif mime_class == "doc":
            return "ebook"

        return {"video": "video", "image": "image",
                "audio": "music", "doc": "ebook"}[mime_class]
    if mime_class == "archive":
        # 压缩包看内容名
        low = f"{fname} {text}".lower()
        if any(x in low for x in (".apk", "游戏", "汉化", "mod")):
            return "game"
        return "archive"

    blob = f"{text} {fname}"
    for cat, pat in _CAT_RULES:
        if pat.search(blob):
            # 游戏/视频/图片类再判成人向，挪到 adult_* 便于单独筛选
            if cat in ("game", "video", "image") and _ADULT.search(blob):
                return f"{cat}_adult"
            return cat
    if _ADULT.search(blob):
        return "adult"
    return "other"


# ---------- 标签 ----------

# 关键词词典：资源站高频词，命中即打标。比纯 TF 抽取稳定得多。
_TAG_LEXICON: dict[str, list[str]] = {
    "游戏": ["游戏", "手游", "rpg", "galgame", "slg", "act", "模拟器"],
    "汉化": ["汉化", "中文版", "机翻", "精翻", "官中"],
    "破解": ["破解", "付费破解", "内购", "解锁", "免费版", "pro版"],
    "mod": ["mod", "修改器", "作弊", "金手指", "无限金币"],
    "apk": ["apk", "xapk", "apks", "安装包", "安卓"],
    "pc": ["pc", "windows", "电脑版", "pc端"],
    "视频": ["视频", "影视", "电影", "剧集", "番剧"],
    "动漫": ["动漫", "里番", "里番动漫", "泡面番", "番剧"],
    "漫画": ["漫画", "本子", "同人志", "画集", "条漫"],
    "小说": ["小说", "电子书", "txt", "epub", "完结"],
    "写真": ["写真", "套图", "图集", "摄影", "cos", "cosplay"],
    "音乐": ["音乐", "歌曲", "无损", "flac", "ost", "音声"],
    "asmr": ["asmr", "音声", "耳骚", "催眠"],
    "vpn": ["vpn", "节点", "订阅", "clash", "v2ray", "机场", "加速器"],
    "软件": ["软件", "工具", "app", "客户端", "客户端下载"],
    "教程": ["教程", "攻略", "指南", "安装教程", "使用方法"],
    "合集": ["合集", "汇总", "大全", "资源包", "打包"],
    "更新": ["更新", "新版", "最新", "版本更新", "发布"],
    "nsfw": ["nsfw", "r18", "18+", "成人", "涩", "里番", "黄油"],
    "露出": ["露出", "裸", "走光", "暴露", "野战", "泳装"],
    "吃瓜": ["吃瓜", "曝光", "黑料", "八卦", "爆料", "热搜"],
    "福利": ["福利", "福利姬", "资源群", "私房"],
}
_TAG_INDEX: dict[str, str] = {}
for _tag, _words in _TAG_LEXICON.items():
    for _w in _words:
        _TAG_INDEX.setdefault(_w.lower(), _tag)

_MIME_TAG = {
    "apk": "apk", "video": "视频", "image": "图片", "audio": "音乐",
    "archive": "压缩包", "doc": "文档", "text": "文本",
}


def build_tags(text: str, fname: str, mime_class: str,
               hashtags: list[str]) -> list[str]:
    """标签来源三路，去重后返回。

    1. Telegram 原生 hashtag —— 作者自己打的，最准
    2. 正文里出现的 #xxx
    3. 关键词词典命中（文件名 + 正文）
    """
    out: set[str] = set()
    for h in hashtags or []:
        s = str(h).strip().lstrip("#").lower()
        if s and len(s) <= 24:
            out.add(s)
    for m in re.finditer(r"#([^\s#，。、,；;]{1,24})", text or ""):
        out.add(m.group(1).lower())

    blob = f"{fname} {text}".lower()
    for word, tag in _TAG_INDEX.items():
        if word in blob:
            out.add(tag)

    if mime_class in _MIME_TAG:
        out.add(_MIME_TAG[mime_class])

    # 扩展名也是强标签
    if fname and "." in fname:
        ext = fname.rsplit(".", 1)[-1].lower()
        if 1 < len(ext) <= 8 and ext.isalnum():
            out.add(ext)

    return sorted(out)[:16]


# ---------- 字段归一 ----------

_MIME_CLASS = [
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
    ".tar": "archive", ".gz": "archive", ".xz": "archive",
    ".mp4": "video", ".mkv": "video", ".avi": "video", ".mov": "video",
    ".webm": "video", ".flv": "video", ".ts": "video", ".m3u8": "video",
    ".mp3": "audio", ".flac": "audio", ".wav": "audio", ".m4a": "audio",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image",
    ".pdf": "doc", ".epub": "doc", ".mobi": "doc", ".azw3": "doc",
    ".txt": "doc", ".doc": "doc", ".docx": "doc",
    ".exe": "binary", ".msi": "binary", ".dmg": "binary", ".deb": "binary",
}


def mime_class_of(mime: str, fname: str) -> tuple[str, str]:
    ext = ""
    if fname:
        i = fname.rfind(".")
        if 0 <= i < len(fname) - 1 and len(fname) - i <= 12:
            ext = fname[i:].lower()
    if ext in _EXT_CLASS:
        return ext, _EXT_CLASS[ext]
    if mime:
        low = mime.lower()
        for pat, cls in _MIME_CLASS:
            if pat.search(low):
                return ext, cls
    return ext, "other"


def ts_of(dt) -> int | None:
    if not dt:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    return None


def detect_lang(text: str) -> str:
    if not text:
        return ""
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    total = cjk + latin
    if not total:
        return "other"
    return "zh" if cjk / total > 0.3 else "en"


# ---------- 数据库 ----------

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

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
  category    TEXT    NOT NULL DEFAULT 'other',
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

CREATE INDEX IF NOT EXISTS i_cat    ON messages(category, date_ts DESC);
CREATE INDEX IF NOT EXISTS i_kind   ON messages(mime_class, size DESC);
CREATE INDEX IF NOT EXISTS i_size   ON messages(size DESC) WHERE size > 0;
CREATE INDEX IF NOT EXISTS i_date   ON messages(date_ts DESC);
CREATE INDEX IF NOT EXISTS i_channel ON messages(channel, date_ts DESC);
CREATE INDEX IF NOT EXISTS i_hasfile ON messages(has_file, date_ts DESC);

CREATE TABLE IF NOT EXISTS tags (
  channel TEXT NOT NULL,
  id      INTEGER NOT NULL,
  tag     TEXT NOT NULL,
  PRIMARY KEY (channel, id, tag)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS i_tag ON tags(tag, channel, id);

CREATE TABLE IF NOT EXISTS channels (
  cid        TEXT PRIMARY KEY,
  title      TEXT NOT NULL DEFAULT '',
  username   TEXT NOT NULL DEFAULT '',
  kind       TEXT NOT NULL DEFAULT '',
  participants INTEGER,
  n_msgs     INTEGER NOT NULL DEFAULT 0,
  n_files    INTEGER NOT NULL DEFAULT 0,
  bytes      INTEGER NOT NULL DEFAULT 0,
  first_ts   INTEGER,
  last_ts    INTEGER,
  indexed_at INTEGER,
  complete   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS terms (
  term TEXT PRIMARY KEY,
  df   INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
"""

_ROW = """
INSERT OR REPLACE INTO messages (
  channel, id, date_ts, text, file_name, ext, size, mime, mime_class, category,
  media, duration, width, height, views, forwards, reactions,
  has_link, has_file, is_service, is_forward, grouped_id, topic_id,
  author, lang, txt_len
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


# ---------- 采集 ----------

# 更宽的频道/群元数据（participants_count 在 iter_dialogs 里常是 None，
# 以前导致 /api/channels 按人数排序失效）。只在建/更新 channels 行时多查一次。
async def _channel_meta(client, ent) -> dict:
    meta: dict = {}
    try:
        from telethon.tl.functions.channels import GetFullChannelRequest
        if type(ent).__name__ == "Channel":
            full = await client(GetFullChannelRequest(ent))
            fc = full.full_chat
            meta["participants"] = getattr(fc, "participants_count", None)
            meta["about"] = (getattr(fc, "about", "") or "")[:200]
    except Exception:
        pass
    return meta


async def collect_channel(client, ent, dialogs_meta: dict, cap: int,
                          conn: sqlite3.Connection, delay: float) -> dict:
    """读一个频道最新 cap 条，写库。返回统计。"""
    cid = f"-100{ent.id}" if getattr(ent, "megagroup", False) or \
        type(ent).__name__ == "Channel" else str(ent.id)
    # 统一用 -100 前缀（supergroup/channel 的真实 id 形式）
    if type(ent).__name__ == "Channel":
        cid = f"-100{ent.id}"
    else:
        cid = str(ent.id)

    title = getattr(ent, "title", "") or ""
    username = getattr(ent, "username", "") or ""

    conn.execute("DELETE FROM messages WHERE channel=?", (cid,))
    conn.execute("DELETE FROM tags WHERE channel=?", (cid,))

    n = files = total_bytes = 0
    first_ts = last_ts = None
    rows: list[tuple] = []
    tag_rows: list[tuple] = []

    t0 = time.time()
    try:
        async for m in client.iter_messages(ent, limit=cap):
            if m is None:
                continue
            text = m.message or ""
            doc = m.document
            photo = m.photo
            fname = ""
            size = None
            mime = ""
            media = ""
            duration = width = height = None

            if doc is not None:
                media = "document"
                size = getattr(doc, "size", None)
                for a in getattr(doc, "attributes", []) or []:
                    an = type(a).__name__
                    if an == "DocumentAttributeFilename":
                        fname = a.file_name or ""
                    elif an == "DocumentAttributeVideo":
                        media = "video"
                        duration = int(a.duration) if a.duration else None
                        width, height = a.w, a.h
                    elif an == "DocumentAttributeAudio":
                        media = "audio"
                        duration = int(a.duration) if a.duration else None
                    elif an == "DocumentAttributeAnimated":
                        media = "gif"
                mime = getattr(doc, "mime_type", "") or ""
            elif photo is not None:
                media = "photo"
                mime = "image/jpeg"

            if not fname and not mime and hasattr(m, "web_preview") and m.web_preview:
                media = "webpage"

            ext, mcls = mime_class_of(mime, fname)
            cat = classify(text, fname, mcls, title)
            htags = []
            for e in (m.entities or []):
                if type(e).__name__ == "MessageEntityHashtag":
                    try:
                        htags.append(text[e.offset:e.offset + e.length])
                    except Exception:
                        pass
            tags = build_tags(text, fname, mcls, htags)

            views = getattr(m, "views", None)
            fwd = getattr(m, "forwards", None)
            reax = 0
            if getattr(m, "reactions", None) and m.reactions.results:
                reax = sum(r.count for r in m.reactions.results)

            rows.append((
                cid, m.id, ts_of(m.date), text[:4000], fname, ext, size, mime, mcls,
                cat, media, duration, width, height, views, fwd, reax,
                1 if (m.entities and any(type(e).__name__ == "MessageEntityUrl"
                                         for e in m.entities)) else 0,
                1 if (size or fname) else 0,
                1 if getattr(m, "action", None) else 0,
                1 if getattr(m, "fwd_from", None) else 0,
                getattr(m, "grouped_id", None),
                getattr(m, "topic_id", None) or (
                    m.reply_to.reply_to_top_id if getattr(m, "reply_to", None) else None),
                "", detect_lang(text), len(text),
            ))
            for t in tags:
                tag_rows.append((cid, m.id, t))

            n += 1
            if size:
                files += 1
                total_bytes += size
            ts = ts_of(m.date)
            if ts:
                first_ts = ts if first_ts is None else min(first_ts, ts)
                last_ts = ts if last_ts is None else max(last_ts, ts)

            if len(rows) >= 500:
                conn.executemany(_ROW, rows)
                conn.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)",
                                 tag_rows)
                conn.commit()
                rows.clear()
                tag_rows.clear()
            if delay:
                await asyncio.sleep(0)

        if rows:
            conn.executemany(_ROW, rows)
            conn.executemany("INSERT OR IGNORE INTO tags VALUES (?,?,?)", tag_rows)
            conn.commit()

        meta = dialogs_meta.get(ent.id, {})
        conn.execute(
            "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, title, username, meta.get("kind", ""),
             meta.get("participants"), n, files, total_bytes,
             first_ts, last_ts, int(time.time()), 1))
        conn.commit()
    except Exception as e:
        conn.execute(
            "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, title, username, dialogs_meta.get(ent.id, {}).get("kind", ""),
             dialogs_meta.get(ent.id, {}).get("participants"), n, files,
             total_bytes, first_ts, last_ts, int(time.time()), 0))
        conn.commit()
        raise

    return {"cid": cid, "title": title, "n": n, "secs": time.time() - t0,
            "complete": True}


async def run(args) -> int:
    api_id, api_hash = _cred("api_id"), _cred("api_hash")
    if not api_id.isdigit() or not api_hash:
        raise SystemExit("缺少 api_id/api_hash")

    db = Path(args.db).expanduser()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('version','2')")
    conn.commit()

    sess = _session_copy()
    from telethon import TelegramClient

    client = TelegramClient(str(sess), int(api_id), api_hash,
                            proxy=parse_proxy(getattr(args, "proxy", "")))
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("session 未授权")

    try:
        dialogs = []
        meta: dict[int, dict] = {}
        existing: set[str] = set()
        for (cid_prev,) in conn.execute(
                "SELECT cid FROM channels WHERE complete=1"):
            existing.add(cid_prev)
        async for d in client.iter_dialogs():
            ent = d.entity
            if type(ent).__name__ not in ("Channel", "Chat"):
                continue
            if args.only and (getattr(ent, "username", "") or "") not in args.only \
                    and str(ent.id) not in args.only:
                continue
            cid_guess = (f"-100{ent.id}" if type(ent).__name__ == "Channel"
                         else str(ent.id))
            if getattr(args, "new_only", False) and cid_guess in existing:
                continue
            dialogs.append(ent)
            meta[ent.id] = {
                "kind": ("forum" if getattr(ent, "forum", False)
                         else "broadcast" if getattr(ent, "broadcast", False)
                         else "supergroup" if type(ent).__name__ == "Channel"
                         else "group"),
                "participants": getattr(ent, "participants_count", None),
            }
        # 补齐人数：iter_dialogs 里 participants_count 常缺失（实测 200 个里 150+ 为 None）
        for ent in dialogs:
            if meta[ent.id].get("participants") is None:
                extra = await _channel_meta(client, ent)
                if extra.get("participants"):
                    meta[ent.id]["participants"] = extra["participants"]

        dialogs.sort(key=lambda e: -(meta.get(e.id, {}).get("participants") or 0))
        if args.limit:
            dialogs = dialogs[:args.limit]

        if args.list:
            print(f"{'标题':<34}{'用户名':<24}{'类型':<12}{'成员':>9}")
            print("-" * 82)
            for e in dialogs:
                m = meta[e.id]
                print(f"{(getattr(e,'title','') or '')[:32]:<34}"
                      f"{('@'+(getattr(e,'username','') or '-')):<24}"
                      f"{m['kind']:<12}{(m['participants'] or 0):>9,}")
            return 0

        print(f"准备采集 {len(dialogs)} 个频道，每频道最多 {args.cap} 条")
        t_all = time.time()
        done = 0
        skipped = 0
        for i, ent in enumerate(dialogs, 1):
            cid = f"-100{ent.id}" if type(ent).__name__ == "Channel" else str(ent.id)
            if args.skip_existing:
                row = conn.execute(
                    "SELECT complete FROM channels WHERE cid=?", (cid,)).fetchone()
                if row and row[0]:
                    skipped += 1
                    continue
            try:
                r = await collect_channel(client, ent, meta, args.cap, conn,
                                          args.delay)
                done += 1
                print(f"[{i}/{len(dialogs)}] {r['n']:>6,} 条 "
                      f"{r['secs']:>5.1f}s  {r['title'][:26]}", flush=True)
            except Exception as e:
                print(f"[{i}/{len(dialogs)}] 失败 {type(e).__name__}: {e} "
                      f"{(getattr(ent,'title','') or '')[:26]}", flush=True)
                await asyncio.sleep(2)

        print(f"\n完成 {done} 个，跳过 {skipped} 个，"
              f"总耗时 {(time.time()-t_all)/60:.1f} 分钟")
    finally:
        await client.disconnect()
        shutil.rmtree(sess.parent, ignore_errors=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="采集全部已加入频道的元数据")
    ap.add_argument("--db", default="~/tgdata/tgsearch.db")
    ap.add_argument("--cap", type=int, default=2000,
                    help="每频道最多取多少条（默认 2000）")
    ap.add_argument("--limit", type=int, default=0, help="只做前 N 个频道")
    ap.add_argument("--only", action="append", default=[],
                    help="只做指定 username 或 id（可重复）")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--skip-existing", action="store_true")
    ap.add_argument("--new-only", action="store_true",
                    help="只采集 channels 表里还没有的频道（新增频道用，不重采旧频道）")
    ap.add_argument("--delay", type=float, default=0.0)
    ap.add_argument("--proxy", default=os.environ.get("TGSEARCH_TG_PROXY", ""),
                    help="socks5://127.0.0.1:7897；板子上直连 Telegram 超时必须走代理")
    a = ap.parse_args()
    return asyncio.run(run(a))


if __name__ == "__main__":
    sys.exit(main())
