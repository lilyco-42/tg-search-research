# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与
[语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] - 2026-12-15

点击/停留行为信号（网站推荐式排序）+ 频道目录扩容。

### Added

- **行为信号（第 9 信号）**：`rust/src/behavior.rs`，匿名聚合计数（曝光/点击/停留），
  30 天半衰期衰减，10 秒周期原子落盘 `behavior.json`；精排权重 0.6，冷启动为 0；
  `POST /api/events`（`imp`/`click`/`stay`/`query`）、`GET /api/insights`（CTR、平均点击前
  停留、停留满意率/存留率、热门查询、点击前列文档）、`GET /api/suggest`（真实查询热度推荐）
- **前端埋点**：`web/src/track.ts` + `App.tsx` / `HitCard.tsx`，曝光、点击（带展示→点击
  dwell_ms）、切词/翻页/隐藏/卸载停留结算；`sendBeacon`/`keepalive` 不阻塞交互
- **机器人行为**：结果页/inline 曝光、`chosen_inline_result` 点击、下次交互结算停留；
  `/ch` 频道目录分页（每页 8 条）+ 展示目录条目简介
- **频道扩容**：`bot/dir_collect.py` 从消息内 `t.me` 链接只读解析公开频道目录（不 join、
  不读消息，`directory.json` 150 条）；`collect.py` 新增 `--new-only` 与 `--proxy`，
  新频道补 `participants`；`/api/channels` 合并已加入与公开目录（标注 `source`）
- **文档**：docs/06 补行为信号公式、docs/09 补 §10、docs/11 对标更新

### Fixed

- 补齐漏采的 `@arknightsmod`（`明日方舟MOD`，242 条），重建索引后 201 频道 / 372,503 条
- `/api/channels` 从索引侧车改读 SQLite `channels` 表，包含 0 消息受限频道

[1.1.0]: https://github.com/lilyco-42/tg-search-research/releases/tag/v1.1.0

## [1.0.0] - 2026-12-15

首个正式版本：Rust 重写的 Telegram 频道元数据检索服务 + 对标极搜的搜索机器人。

### Added

- **检索服务 `tgsearch serve`**（axum 0.7 + tantivy 0.22）
  - 中文 1/2-gram（`ngram(1,2)`）索引，索引侧/查询侧共用 `lilyco_search::analyze::grams`
  - 三档匹配：`Relaxed`（默认，召回优先）/ `Balanced` / `Strict`
  - BM25 归一化 + 8 信号可解释精排（精确子串 / ChannelRank / 新鲜度 / 热度 / 质量 /
    极短惩罚 / 文件名命中），排序信号全部进 fast field，回表只取最终页
  - `GET /api/search`（`q` `page` `cat` `file` `min_size` `limit`，`limit` 1..=50）
  - `GET /api/hot`（6 个高频种子词检索 + 精排去重，替代慢速全表排序）
  - `GET /api/channels?q=`（频道搜索，按参与人数降序）
  - `GET /api/stats`、`GET /api/health`、`GET /img/:cid/:mid` 缩略图
  - 自描述端点：`/llms.txt`、`/.well-known/agent.json`、`/openapi.json`、`/themes`
- **机器人 `tgsearch bot`**（对标极搜，走本机 HTTP 不重复开索引）
  - 长轮询（ureq + rustls/ring，支持 HTTP 代理），409 指数退避重试
  - 私聊纯文本、`/search`、`/search +分类 关键词`、inline `@bot 关键词`（20 条 article）
  - 命令：`/start` `/help` `/search` `/hot` `/reso` `/ch` `/daoh` `/cats` `/stats`
    `/submit` `/report`
  - inline keyboard 分页（每页 6 条，上限 20 页 / 120 条）与分类切换
  - 文件帖/纯文字帖分别渲染，HTML 转义 + 关键词高亮 + 3800 字节分页截断
  - 每用户 60 秒滑动窗口限流（默认 20 次，`TGSEARCH_BOT_RATE` 可调）
  - `/submit`、`/report` 只追加 JSONL 到 `TGSEARCH_BOT_DATA`，不建库、不自动 join
  - `TGSEARCH_BOT_SAFE=1` 可选过滤成人分类并在页脚说明
- **检索内核 `lilyco-search`**（独立 crate，见 [Lyco-team/lilyco](https://github.com/Lyco-team/lilyco)）
  - 纯算法层 `analyze` / `schema` / `rerank` 为 `no_std`，可编 `thumbv7em-none-eabi`；
    `engine` 因 tantivy 依赖 `std` 保留在 `std` feature 下
  - 字段权重改为查询侧 `BoostQuery`；精确子串看原文而非仅 gram
- **Web 前端**（React 19 + Vite + Tailwind v4）：移动端零横向溢出、触控热区 ≥44px、
  输入框 16px、点击结果跳 Telegram App
- **CLI / MCP**：`tgsearch cli search --q ...`、`tgsearch mcp`（stdio）
- **部署**：`deploy.sh` 交叉编译 aarch64-musl 静态二进制并部署；`deploy/` 下提供
  systemd user unit 与 `bot.env.example`
- **文档**：`docs/00`–`docs/11`，其中 [`docs/11-对标极搜.md`](docs/11-对标极搜.md) 为
  极搜能力逐项对照与差距清单

### Fixed

- 抽取 `lilyco-search` 时修掉四个线上缺陷（详见 `docs/10`）：BM25 原始值未归一化导致精排
  权重失效、`fname` 未 stored 导致精确命中失效、`FastFields` 每 doc 查列导致 170–370ms
  退化、`MatchMode` 真值与评估口径不一致
- 相对截断（`rel_top`）修正；axum 0.7 路径参数 `:cid/:mid` 修正
- 409 Conflict 从直接退出改为指数退避，避免 systemd 重启循环与旧实例互踢

[1.0.0]: https://github.com/lilyco-42/tg-search-research/releases/tag/v1.0.0
