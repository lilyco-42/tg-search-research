"""极搜风格的 TG 资源搜索机器人（跑在 Radxa A7A 上）。

对标「极搜」的核心体验：
  1. 在任意聊天里 @bot 关键词   → inline 结果，直接点开就能看
  2. 私聊 /search 关键词        → 分页列表，带文件大小、频道、跳转链接
  3. 结果按 BM25 相关度排序，中文 2 字词、单字、apk/mod 这类 ASCII 都能搜

只用 long polling，不需要公网 IP、不需要域名、不需要反向代理。
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      InlineQueryResultArticle, InputTextMessageContent,
                      Update)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, InlineQueryHandler, MessageHandler,
                          filters)

import tokens
from hybrid import HybridSearch, Result

log = logging.getLogger("tgsearch")

# ---------- 配置 ----------

TOKEN = os.environ.get("TGSEARCH_TOKEN", "")
DATA_DIR = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
PAGE = 8                    # 每页结果数
INLINE_MAX = 20             # inline 最多给几个
MAX_QUERY_LEN = 64
RECALL = 200                # 宽召回条数，精排从这里选


# ---------- 数据装载 ----------

@dataclass
class Hit:
    """一条搜索结果，带上展示需要的元数据。"""

    msg_id: int
    channel: str
    channel_title: str
    channel_username: str
    body: str
    fname: str
    size: int | None
    mime: str | None
    date: str | None
    score: float
    tags: list[str] = field(default_factory=list)

    @property
    def link(self) -> str:
        """有公开用户名就用 t.me/username，否则用 t.me/c/<id>/<msg>。"""
        if self.channel_username:
            return f"https://t.me/{self.channel_username}/{self.msg_id}"
        cid = self.channel
        if cid.startswith("-100"):
            return f"https://t.me/c/{cid[4:]}/{self.msg_id}"
        return f"https://t.me/c/{cid}/{self.msg_id}"

    @property
    def human_size(self) -> str:
        n = self.size or 0
        if n <= 0:
            return ""
        for unit in ("B", "KiB", "MiB", "GiB"):
            if n < 1024:
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} TiB"

    @property
    def title(self) -> str:
        t = re.sub(r"\s+", " ", (self.body or "")).strip()
        if not t:
            t = re.sub(r"\s+", " ", self.fname or "").strip()
        if not t:
            t = f"消息 {self.msg_id}"
        return t[:90]

    def snippet(self, width: int = 120) -> str:
        """优先展示能匹配到内容的那一段，否则取开头。"""
        t = re.sub(r"\s+", " ", (self.body or "")).strip()
        if not t:
            return ""
        return t[:width] + ("…" if len(t) > width else "")



_HIGHLIGHT = re.compile(rf"[{tokens.CJK}]+|[A-Za-z0-9_.\-/]+")


def highlight(text: str, query: str, width: int = 120) -> str:
    """截取包含关键词的那一段，并把命中的片段包成 <b>。

    为什么不直接高亮全文：TG 单条消息上限 4096 字符，正文容易超；
    而且用户只关心「关键词在哪个上下文里」，取一个窗口更有效。
    """
    if not text:
        return ""
    t = re.sub(r"\s+", " ", text).strip()
    q = query.strip()
    pos = t.lower().find(q.lower()) if q else -1
    if pos < 0:
        for g in tokens.grams(q):
            pos = t.lower().find(g)
            if pos >= 0:
                break
    if pos < 0:
        return html.escape(t[:width] + ("…" if len(t) > width else ""))
    start = max(0, pos - width // 3)
    end = min(len(t), start + width)
    seg = t[start:end]
    safe = html.escape(seg)
    # 高亮原文里所有出现的查询串（大小写不敏感）
    if q:
        safe = re.sub(
            rf"({re.escape(html.escape(q))})",
            r"<b>\1</b>", safe, flags=re.I)
    return ("…" if start else "") + safe + ("…" if end < len(t) else "")


def render_hit(h: Hit, n: int, query: str = "") -> str:
    head = f"<b>{n}. {html.escape(h.title[:80])}</b>"
    lines = [head]
    meta = []
    if h.human_size:
        meta.append(h.human_size)
    if h.mime:
        meta.append(html.escape(h.mime.split("/")[-1]))
    if h.date:
        meta.append(h.date[:10])
    if h.tags:
        meta.append(" ".join("#" + html.escape(t) for t in h.tags[:3]))
    if meta:
        lines.append("<i>" + " · ".join(meta) + "</i>")
    if h.fname:
        lines.append(f"📄 <code>{html.escape(h.fname[:70])}</code>")
    snip = highlight(h.body, query) if query else h.snippet()
    if snip and snip != h.fname:
        lines.append(snip)
    lines.append(f'🔗 <a href="{h.link}">{html.escape(h.channel_title)}</a>')
    return "\n".join(lines)


def page_text(query: str, hits: list[Hit], page: int, total: int,
              meta: dict[str, Any]) -> str:
    if not hits:
        return (f"🔍 <b>{html.escape(query)}</b>\n\n"
                f"没找到结果。试试更短的关键词，或者只留中文/英文主体。")
    start = page * PAGE
    head = (f"🔍 <b>{html.escape(query)}</b> — 共 {total} 条"
            f"（{meta.get('ms', 0):.0f} ms）\n")
    body = "\n\n".join(render_hit(h, start + i + 1, query)
                       for i, h in enumerate(hits))
    return head + "\n" + body


def page_kb(query: str, page: int, total: int) -> InlineKeyboardMarkup | None:
    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(
            "← 上一页", callback_data=f"p|{page - 1}|{query[:40]}"))
    pages = (total + PAGE - 1) // PAGE
    if page + 1 < pages:
        buttons.append(InlineKeyboardButton(
            "下一页 →", callback_data=f"p|{page + 1}|{query[:40]}"))
    return InlineKeyboardMarkup([buttons]) if buttons else None


# ---------- 应用 ----------

class Bot:
    """把 hybrid 引擎包装成 TG 展示层。

    分工：
      search_core.Tantivy  → 召回（中文 1/2-gram，快且召回全）
      catalog.db           → 结构化元数据（类型/大小/标签）
      ranker               → 精排（7 个可解释信号）
    这里只负责「把 Result 变成 TG 能展示的东西」，不含检索逻辑。
    """

    def __init__(self) -> None:
        self.hybrid: HybridSearch | None = None
        self._meta: dict[str, tuple[str, str]] = {}

    def ready(self) -> bool:
        return self.hybrid is not None

    def reload(self) -> None:
        idx = DATA_DIR / "index"
        paths = [p for p in idx.glob("*.tantivy") if p.is_dir()]
        catalog = idx / "catalog.db"
        if not paths or not catalog.is_file():
            log.warning("缺少索引：需要 *.tantivy 目录和 catalog.db")
            self.hybrid = None
            return
        self.hybrid = HybridSearch(paths, catalog)
        self._meta = self.hybrid._meta
        log.info("搜索就绪：%d 索引 + catalog", len(paths))

    def channels(self) -> dict[str, tuple[str, str]]:
        return self._meta

    def do_search(self, query: str, limit: int = 200) -> tuple[list[Hit], dict]:
        t0 = time.perf_counter()
        if not self.hybrid:
            return [], {"recall": 0, "kept": 0, "ms": 0.0}
        results, meta = self.hybrid.search(query, limit=limit, recall=RECALL)
        hits = [to_hit(r) for r in results]
        meta["ms"] = (time.perf_counter() - t0) * 1000
        return hits, meta


def to_hit(r: Result) -> Hit:
    return Hit(msg_id=r.msg_id, channel=r.channel,
               channel_title=r.channel_title,
               channel_username=r.channel_username,
               body=r.body, fname=r.fname, size=r.size,
               mime=r.mime or r.mime_class, date=_ts_to_iso(r.date_ts),
               score=r.score, tags=r.tags)


def _ts_to_iso(ts: int | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
    except (ValueError, OSError, OverflowError):
        return None


BOT = Bot()


# ---------- handlers ----------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "👋 <b>资源搜索</b>\n\n"
        "直接在对话里发关键词就行，或者在任意聊天里 <code>@"
        f"{(await ctx.bot.get_me()).username} 关键词</code> 搜索。\n\n"
        "<b>能搜什么</b>\n"
        "· 中文两字词：游戏、更新、破解\n"
        "· 单字：游、剧\n"
        "· 文件名片段：apk、mod、VIP\n\n"
        "<b>命令</b>\n"
        "/search 关键词 — 搜索\n"
        "/stats — 索引状态\n"
        "/reload — 重建索引（管理员）"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not BOT.hybrid:
        await update.effective_message.reply_text("索引未就绪")
        return
    c = BOT.hybrid.conn
    n_ch = c.execute("SELECT count(*) FROM channels").fetchone()[0]
    total = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    files = c.execute("SELECT count(*) FROM messages WHERE has_file=1").fetchone()[0]
    n_terms = c.execute("SELECT count(*) FROM terms").fetchone()[0]
    text = (f"📊 <b>索引状态</b>\n\n"
            f"频道：{n_ch}\n"
            f"消息：{total:,}\n"
            f"文件：{files:,}\n"
            f"词表：{n_terms:,}\n"
            f"搜索：{'就绪' if BOT.ready() else '未就绪'}")
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_reload(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("重建索引中…")
    BOT.reload()
    await update.effective_message.reply_text(
        f"完成：{len(BOT.channels())} 个频道")


async def cmd_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = " ".join(ctx.args).strip()
    if not q:
        await update.effective_message.reply_text("用法：/search 关键词")
        return
    await do_reply(update.effective_message, q, 0)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """私聊里直接发词就搜，省掉 /search。"""
    msg = update.effective_message
    q = (msg.text or "").strip()
    if not q or q.startswith("/"):
        return
    await do_reply(msg, q, 0)


async def do_reply(msg, query: str, page: int) -> None:
    if len(query) > MAX_QUERY_LEN:
        await msg.reply_text(f"关键词太长（上限 {MAX_QUERY_LEN} 字）")
        return
    hits, meta = BOT.do_search(query, limit=(page + 1) * PAGE + PAGE)
    chunk = hits[page * PAGE:(page + 1) * PAGE]
    text = page_text(query, chunk, page, len(hits), meta)
    kb = page_kb(query, page, len(hits))
    await msg.reply_text(text, parse_mode=ParseMode.HTML,
                         reply_markup=kb, disable_web_page_preview=True)


async def on_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    try:
        _, page_s, query = q.data.split("|", 2)
        page = int(page_s)
    except (ValueError, AttributeError):
        return
    hits, meta = BOT.do_search(query, limit=(page + 1) * PAGE + PAGE)
    chunk = hits[page * PAGE:(page + 1) * PAGE]
    text = page_text(query, chunk, page, len(hits), meta)
    kb = page_kb(query, page, len(hits))
    await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                              reply_markup=kb,
                              disable_web_page_preview=True)


async def on_inline(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """@bot 关键词 —— 这是极搜最核心的入口。"""
    iq = update.inline_query
    query = (iq.query or "").strip()
    if not query:
        await iq.answer([], cache_time=1,
                        switch_pm_text="输入关键词开始搜索",
                        switch_pm_parameter="start")
        return
    if len(query) > MAX_QUERY_LEN:
        await iq.answer([], cache_time=1,
                        switch_pm_text="关键词太长", switch_pm_parameter="start")
        return

    hits, meta = BOT.do_search(query, limit=INLINE_MAX)
    results = []
    for h in hits:
        body = render_hit(h, 1, query)
        lines = [h.title]
        if h.human_size:
            lines.append(h.human_size)
        if h.fname:
            lines.append(h.fname)
        results.append(InlineQueryResultArticle(
            id=f"{h.channel}:{h.msg_id}",
            title=h.title[:64] or h.fname[:64],
            description=" · ".join(x for x in (h.human_size, h.fname,
                                               h.channel_title) if x)[:120],
            input_message_content=InputTextMessageContent(
                body, parse_mode=ParseMode.HTML,
                disable_web_page_preview=False),
            url=h.link,
            thumb_url=None,
        ))
    if not results:
        await iq.answer([], cache_time=5,
                        switch_pm_text=f"「{query}」无结果",
                        switch_pm_parameter="start")
        return
    await iq.answer(results, cache_time=30, is_personal=True)


def build() -> Application:
    if not TOKEN:
        raise SystemExit("需要环境变量 TGSEARCH_TOKEN（BotFather 拿的 token）")
    app = (Application.builder()
           .token(TOKEN)
           .read_timeout(30)
           .write_timeout(30)
           .build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("reload", cmd_reload))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CallbackQueryHandler(on_page, pattern=r"^p\|"))
    app.add_handler(InlineQueryHandler(on_inline))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    BOT.reload()
    if not BOT.ready():
        log.warning("还没有 Tantivy 索引，先跑 build_index.py")
    app = build()
    log.info("开始 long polling")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
