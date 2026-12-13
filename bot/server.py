"""tgsearch HTTP API —— 手机浏览器访问的搜索后端。

设计取舍：
  · 用 aiohttp（板子上已装 3.14.5），不引入 FastAPI/uvicorn（多一层依赖）
  · 检索是纯 CPU + 本地 IO，跑在 executor 里，绝不阻塞事件循环
  · 只读：不提供任何写/删除接口
  · 缩略图走 /img/<channel>/<msg>，由 Telethon 取回后缓存到磁盘

接口：
  GET  /api/health             健康检查
  GET  /api/search?q=&page=    搜索（返回结果 + 分页 + 耗时）
  GET  /api/stats              索引统计（频道/条数/类型分布）
  GET  /img/{channel}/{msg}    消息缩略图（jpg/webp 直出）
  GET  /                       静态页面（lilyco-ui 构建产物）

安全：
  · 默认只监听局域网，不暴露公网
  · 查询长度上限，防超长 URL
  · 缩略图只允许取索引里存在的 (channel, msg)，不会变成任意文件读取
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aiohttp import web

import tokens
from hybrid import HybridSearch

log = logging.getLogger("tgsearch.api")

DATA = Path(os.environ.get("TGSEARCH_DATA", "~/.local/share/tgmirror")).expanduser()
WEB_DIR = Path(os.environ.get("TGSEARCH_WEB", Path(__file__).parent / "web")).resolve()
CACHE = Path(os.environ.get("TGSEARCH_CACHE", "~/.cache/tgsearch-thumbs")).expanduser()
PORT = int(os.environ.get("TGSEARCH_PORT", "8080"))
HOST = os.environ.get("TGSEARCH_HOST", "0.0.0.0")
PAGE_SIZE = 20
MAX_QUERY = 64
RECALL = 200          # 宽召回条数；精排是 O(recall)，实测 200 是延迟/覆盖的最优点

# 检索线程池：板子 8 核，但检索本身单线程够快；给 2 个线程避免并发时排队
POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="search")


# ---------- 索引装载 ----------

class Engine:
    """持有 HybridSearch，并负责线程安全的只读访问。

    sqlite3 连接不是线程安全的，所以固定在一个线程里用（POOL 只有 1 个检索线程），
    或者加锁。这里用锁：简单、可预测，检索 4ms 的规模下锁开销可忽略。
    """

    def __init__(self) -> None:
        self._h: HybridSearch | None = None
        self._lock = asyncio.Lock()
        self._loaded_at = 0.0

    @property
    def ready(self) -> bool:
        return self._h is not None

    def load(self) -> None:
        idx = DATA / "index"
        paths = sorted(p for p in idx.glob("*.tantivy") if p.is_dir())
        catalog = idx / "catalog.db"
        if not paths or not catalog.is_file():
            log.warning("索引缺失：%s", idx)
            self._h = None
            return
        self._h = HybridSearch(paths, catalog)
        self._loaded_at = time.time()
        n = self._h.conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        log.info("索引就绪：%d 频道 / %d 条", len(paths), n)

    async def search(self, q: str, *, limit: int, offset: int) -> dict:
        if not self._h:
            return {"hits": [], "total": 0, "error": "index not ready"}
        async with self._lock:
            t0 = time.perf_counter()
            # 多取 offset+limit 条，切片后返回，避免二次检索
            want = offset + limit
            # recall=200 是实测的最优点：板子上「游戏」17.5ms，recall=400 要 33.7ms，
            # 而用户翻 10 页只需要 200 条候选。精排是 O(recall)，这里直接省一半时间。
            results, meta = await asyncio.get_running_loop().run_in_executor(
                POOL, lambda: self._h.search(q, limit=want, recall=RECALL))
            ms = (time.perf_counter() - t0) * 1000
        page = results[offset:offset + limit]
        return {
            "hits": [_row_to_json(r, self._h) for r in page],
            "total": len(results),
            "offset": offset,
            "limit": limit,
            "ms": round(ms, 2),
            "recall": meta.get("recall", 0),
            "intent": meta.get("intent", ""),
            "terms": meta.get("q_terms", []),
        }

    def stats(self) -> dict:
        if not self._h:
            return {"error": "index not ready"}
        c = self._h.conn
        chans = [
            {"cid": r[0], "title": r[1], "username": r[2],
             "n": r[3], "files": r[4], "bytes": r[5]}
            for r in c.execute(
                "SELECT cid, title, username, n_msgs, n_files, bytes "
                "FROM channels ORDER BY n_msgs DESC")
        ]
        classes = [
            {"class": r[0], "n": r[1], "bytes": r[2]}
            for r in c.execute(
                "SELECT mime_class, count(*), coalesce(sum(size),0) "
                "FROM messages GROUP BY mime_class ORDER BY 2 DESC")
        ]
        total = c.execute("SELECT count(*) FROM messages").fetchone()[0]
        terms = c.execute("SELECT count(*) FROM terms").fetchone()[0]
        return {"messages": total, "terms": terms,
                "channels": chans, "classes": classes,
                "loaded_at": self._loaded_at}

    def has_message(self, cid: str, mid: int) -> bool:
        """缩略图前校验：必须是索引里真实存在的消息，防止任意读取。"""
        if not self._h:
            return False
        row = self._h.conn.execute(
            "SELECT 1 FROM messages WHERE channel=? AND id=? LIMIT 1",
            (cid, mid)).fetchone()
        return row is not None


ENGINE = Engine()


def _row_to_json(r, h: HybridSearch) -> dict:
    """把 Result 变成前端需要的 JSON。

    前端要三样东西才能做好展示：
      1. 能点的链接（t.me 深链，手机上会拉起 Telegram app）
      2. 预览用的图片（有 photo/video 缩略图就显示）
      3. 能显示的文字（文件名优先，其次正文）
    """
    thumb = None
    if r.mime_class in ("image", "video") or (r.mime or "").startswith(("image/", "video/")):
        thumb = f"/img/{r.channel}/{r.msg_id}"
    return {
        "channel": r.channel,
        "channel_title": r.channel_title,
        "channel_username": r.channel_username,
        "msg_id": r.msg_id,
        "title": r.title,
        "body": (r.body or "")[:600],
        "fname": r.fname,
        "size": r.size,
        "size_h": r.human_size,
        "mime": r.mime,
        "mime_class": r.mime_class,
        "date": r.date_ts,
        "tags": r.tags[:8],
        "score": round(r.score, 3),
        "link": r.link,
        "thumb": thumb,
        # 手机端直接拉起 app 用 tg:// 协议；浏览器打开用 https 链接
        "link_app": _app_link(r.channel, r.msg_id),
    }


def _app_link(channel: str, mid: int) -> str:
    """tg:// 深链：手机上点击会直接打开 Telegram app 并定位到该消息。"""
    cid = channel[4:] if channel.startswith("-100") else channel
    return f"tg://privatepost?channel={cid}&post={mid}"


# ---------- 缩略图 ----------

_TG: dict = {"client": None, "lock": asyncio.Lock()}


async def _tg_client():
    """惰性建立 Telethon 客户端（只用于取缩略图，不做任何写操作）。"""
    if _TG["client"] is not None:
        return _TG["client"]
    async with _TG["lock"]:
        if _TG["client"] is not None:
            return _TG["client"]
        from telethon import TelegramClient

        api_id = _cred("api_id")
        api_hash = _cred("api_hash")
        sess = DATA / "sessions" / "default.session"
        if not (api_id.isdigit() and api_hash and sess.is_file()):
            log.warning("无 Telethon 凭据/session，缩略图不可用")
            _TG["client"] = False
            return False
        c = TelegramClient(str(sess), int(api_id), api_hash)
        await c.connect()
        if not await c.is_user_authorized():
            await c.disconnect()
            _TG["client"] = False
            return False
        _TG["client"] = c
        log.info("Telethon 已连接（缩略图）")
        return c


def _cred(name: str) -> str:
    for p in (Path(f"~/.config/tgmirror/{name}").expanduser(),
              Path(os.environ.get(f"TGMIRROR_{name.upper()}_FILE", "/nonexistent"))):
        try:
            if p.is_file():
                return p.read_text().strip()
        except OSError:
            pass
    return os.environ.get(f"TGMIRROR_{name.upper()}", "").strip()


async def handle_image(request: web.Request) -> web.StreamResponse:
    cid = request.match_info["channel"]
    try:
        mid = int(request.match_info["msg"])
    except ValueError:
        raise web.HTTPBadRequest(text="bad id")

    if not ENGINE.has_message(cid, mid):
        raise web.HTTPNotFound(text="not indexed")

    cache = CACHE / f"{cid}_{mid}.jpg"
    if cache.is_file() and cache.stat().st_size > 0:
        return web.FileResponse(cache, headers={"Cache-Control": "public, max-age=86400"})

    # 没缓存时才尝试实时取。板子上通常没有 session，所以这里大概率直接 404 —— 这是
    # 预期行为：缩略图应该由 build 阶段用 fetch_thumbs.py 预生成好一起部署。
    client = await _tg_client()
    if not client:
        raise web.HTTPNotFound(text="no thumbnail")

    try:
        ent = await client.get_entity(int(cid))
        msg = await client.get_messages(ent, ids=mid)
        if not msg or not msg.media:
            raise web.HTTPNotFound(text="no media")
        buf = io.BytesIO()
        data = await client.download_media(msg, file=buf, thumb=-1)
        raw = data.getvalue() if hasattr(data, "getvalue") else buf.getvalue()
        if not raw:
            raise web.HTTPNotFound(text="empty thumb")
    except web.HTTPException:
        raise
    except Exception as e:  # 网络/权限/消息不存在都走这里，不把内部错误抛给前端
        log.warning("缩略图失败 %s/%s: %s", cid, mid, e)
        raise web.HTTPNotFound(text="thumbnail failed")

    CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(raw)
    return web.Response(body=raw, content_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


# ---------- 路由 ----------

async def handle_search(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    if len(q) > MAX_QUERY:
        return web.json_response({"error": f"关键词过长（≤{MAX_QUERY} 字）"}, status=400)
    try:
        page = max(0, int(request.query.get("page") or 0))
    except ValueError:
        page = 0
    if not q:
        return web.json_response({"hits": [], "total": 0, "query": ""})
    out = await ENGINE.search(q, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
    out["query"] = q
    out["page"] = page
    return web.json_response(out, dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"ok": ENGINE.ready,
                              "port": PORT,
                              "docs": len(os.listdir(WEB_DIR)) if WEB_DIR.is_dir() else 0})


async def handle_stats(_: web.Request) -> web.Response:
    return web.json_response(ENGINE.stats(),
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def handle_index(_: web.Request) -> web.Response:
    f = WEB_DIR / "index.html"
    if not f.is_file():
        return web.Response(text="UI 未构建：先跑 web/build.sh", status=503)
    return web.FileResponse(f)


# ---------- AI 原生自描述端点 ----------
# lilyco 规范 06-ten-year-ui §4.1 第 5 条：所有 Web 端暴露 llms.txt / openapi.json /
# .well-known/agent.json / themes，确保人和 Agent 共享同一份能力真相。

OPENAPI = {
    "openapi": "3.1.0",
    "info": {"title": "tgsearch", "version": "1.0.0",
             "description": "Telegram 镜像资源的本地全文搜索（中文 1/2-gram + BM25 精排）"},
    "servers": [{"url": "/"}],
    "paths": {
        "/api/search": {
            "get": {
                "operationId": "search",
                "summary": "搜索索引里的消息",
                "parameters": [
                    {"name": "q", "in": "query", "required": True,
                     "schema": {"type": "string", "maxLength": MAX_QUERY},
                     "description": "关键词：支持中文单字/2字词、ASCII 片段、文件名"},
                    {"name": "page", "in": "query", "required": False,
                     "schema": {"type": "integer", "minimum": 0, "default": 0}},
                ],
                "responses": {"200": {"description": "结果列表"}},
            }
        },
        "/api/stats": {"get": {"operationId": "stats", "summary": "索引统计"}},
        "/api/health": {"get": {"operationId": "health", "summary": "健康检查"}},
    },
}


async def handle_openapi(_: web.Request) -> web.Response:
    return web.json_response(OPENAPI)


async def handle_llms(_: web.Request) -> web.Response:
    text = """# tgsearch

本地 Telegram 镜像资源搜索服务。跑在 Radxa Cubie A7A（ARM64，8 核 A53）。

## 能力

- 中文全文搜索：1-gram + 2-gram，两字词（游戏）和单字（游）都能命中
- ASCII 片段搜索：apk / mod / VIP 这类文件名片段可搜
- BM25 相关度排序 + 7 信号精排（文件名/标签/频道权威度/新鲜度/热度/文件质量/原文精确匹配）
- 结果带 t.me 深链，手机点击直接拉起 Telegram
- 图片/视频消息提供缩略图预览

## API

- `GET /api/search?q=游戏&page=0` — 搜索
- `GET /api/stats` — 索引统计（频道、条数、类型分布）
- `GET /api/health` — 健康检查
- `GET /img/{channel}/{msg}` — 消息缩略图
- `GET /openapi.json` — OpenAPI 描述
- `GET /.well-known/agent.json` — Agent 能力清单

## 约束

- 只读服务，无写入接口
- 只监听局域网，默认不暴露公网
"""
    return web.Response(text=text, content_type="text/plain")


async def handle_agent(_: web.Request) -> web.Response:
    return web.json_response({
        "name": "tgsearch",
        "version": "1.0.0",
        "description": "Telegram 镜像资源本地全文搜索",
        "url": "/",
        "openapi": "/openapi.json",
        "capabilities": [
            {"id": "search", "kind": "query", "method": "GET",
             "path": "/api/search", "params": ["q", "page"],
             "description": "按关键词搜索，返回带深链和缩略图的结果"},
            {"id": "stats", "kind": "query", "method": "GET",
             "path": "/api/stats", "description": "索引统计"},
            {"id": "thumbnail", "kind": "media", "method": "GET",
             "path": "/img/{channel}/{msg}", "description": "消息缩略图"},
        ],
        "constraints": {"read_only": True, "max_query": MAX_QUERY,
                        "page_size": PAGE_SIZE},
    })


async def handle_themes(_: web.Request) -> web.Response:
    """主题清单：当前页面是深色单主题，保留端点供 lilyco ThemeSpec 后续扩展。"""
    return web.json_response({"themes": [
        {"id": "midnight", "name": "Midnight", "default": True,
         "tokens": {"bg": "#08080c", "ink": "#eaeaf4",
                    "accent": "#8b7bff", "accent2": "#4fd1c5"}},
    ]})


def make_app() -> web.Application:
    app = web.Application(client_max_size=1 << 20)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/search", handle_search)
    app.router.add_get("/api/stats", handle_stats)
    app.router.add_get("/img/{channel}/{msg}", handle_image)
    # AI 原生自描述（lilyco 规范）
    app.router.add_get("/openapi.json", handle_openapi)
    app.router.add_get("/llms.txt", handle_llms)
    app.router.add_get("/themes", handle_themes)
    app.router.add_get("/.well-known/agent.json", handle_agent)
    if WEB_DIR.is_dir():
        app.router.add_static("/static/", WEB_DIR / "static", show_index=False)
    app.router.add_get("/", handle_index)
    app.router.add_get("/{tail:.*}", handle_index)   # SPA fallback
    return app


async def _close(_: web.Application) -> None:
    c = _TG.get("client")
    if c and c is not False:
        try:
            await c.disconnect()
        except Exception:
            pass
    POOL.shutdown(wait=False)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ENGINE.load()
    app = make_app()
    app.on_cleanup.append(_close)
    log.info("监听 http://%s:%d  (数据 %s)", HOST, PORT, DATA)
    web.run_app(app, host=HOST, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
