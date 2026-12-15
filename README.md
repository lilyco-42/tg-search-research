# TG 频道检索：24 方案实测选型 → 已落地 Rust 服务 + 搜索机器人

> **已交付 v1.1.0**：`rust/` 是用 Rust + tantivy + axum + lilyco 重写的服务端，
> 单个 8.6 MiB 静态二进制跑在 Radxa 板上，索引账号已加入的**全部频道**。
> 实测 201 频道 / 37.25 万条（+150 条公开频道目录），板端查询 p50 15 ms；
> v1.1.0 新增**点击/停留行为信号（第 9 信号，网站推荐式排序）**与频道目录扩容：
> 1000 频道压测 p50 2.7 ms —— **延迟与频道数无关**。
>
> 检索内核已抽成独立 crate [`lilyco-search`](https://github.com/Lyco-team/lilyco/tree/main/crates/lilyco-search)：
> 中文 1/2-gram、三档匹配、可解释精排，纯算法层 `no_std`。
>
> 同时提供对标极搜的 Telegram 机器人 `tgsearch bot`（私聊 / `/search` / inline / 分页 / 分类），
> 逐项对照与差距清单见 [`docs/11-对标极搜.md`](docs/11-对标极搜.md)。
>
> - 容量与索引策略 → [`docs/07-容量模型与索引策略.md`](docs/07-容量模型与索引策略.md)
> - 公开入口与推广 → [`docs/12-推广与变现.md`](docs/12-推广与变现.md)

## 在线体验

- 网页：<https://tg.lilyco42.top>（Cloudflare Tunnel → Radxa A7A 本机 `:8080`）
- Telegram 机器人：<https://t.me/lyco_42_bot>（私聊直接发关键词，或任意群 inline）
- 接口自描述：`/llms.txt`、`/openapi.json`、`/themes`、`/.well-known/agent.json`
- 公开入口经 [racknerd-la](docs/12-推广与变现.md) 的反向 SSH + cloudflared 暴露，板端只监听内网；`tgsearch-tunnel.service` 随板子自启。
> - 标签与分类体系 → [`docs/08-标签与分类体系.md`](docs/08-标签与分类体系.md)
> - 架构与实现（含机器人） → [`docs/09-架构与实现.md`](docs/09-架构与实现.md)
> - 抽取内核时修掉的四个缺陷 → [`docs/10-内核抽取时修掉的四个缺陷.md`](docs/10-内核抽取时修掉的四个缺陷.md)
> - 对标极搜 → [`docs/11-对标极搜.md`](docs/11-对标极搜.md)
> - 版本记录 → [`CHANGELOG.md`](CHANGELOG.md)
>
> 下面第一至九章是**选型过程**（为什么是 tantivy 而不是 Turso/SQLite/MongoDB），
> 数字全部在板子上实测。

---

## 交付形态速览

```bash
./deploy.sh                    # 交叉编译 + 部署 + 建索引 + 重启，一条命令

tgsearch serve                 # HTTP :8080（页面 + API + 6 个自描述端点）
tgsearch bot                   # Telegram 搜索机器人（需 TGSEARCH_BOT_TOKEN，见下）
tgsearch cli search --q 露出    # lilyco CLI
tgsearch mcp                   # MCP stdio server，Agent 可直接 tool call
tgsearch index --rebuild       # 重建索引
```

### 机器人 `tgsearch bot`

| 入口 | 用法 |
| --- | --- |
| 私聊 | 直接发关键词：`游戏破解`、`日本写真` |
| 命令 | `/search 关键词`、`/search +游戏 和平精英` |
| inline | 任意聊天 `@<bot> 关键词`（需 BotFather `/setinline` 开启） |
| 热门 | `/hot` 或 `/reso`（6 个高频种子词检索 + 精排，约 60ms） |
| 频道 | `/ch 频道名` 或 `/daoh 频道名`（`t.me` 链接，按人数降序） |
| 分类 | `/cats` 按钮，或 `/search +游戏/+视频/+软件/+电子书…` |
| 其他 | `/start` `/help` `/stats` `/submit 链接` `/report 说明` |

机器人**不重复打开索引**：走本机 `http://127.0.0.1:8080/api/*`，进程 RSS 约 4 MiB。
部署用 `deploy/` 下的两个 systemd user unit + `bot.env`（模板见 `deploy/bot.env.example`，
真实凭据不入库）。关键环境变量：`TGSEARCH_BOT_TOKEN`、`TGSEARCH_BOT_API`、
`TGSEARCH_BOT_PROXY`（板子直连 Telegram 超时，走本机代理）、`TGSEARCH_BOT_PAGE`、
`TGSEARCH_BOT_INLINE`、`TGSEARCH_BOT_SAFE`、`TGSEARCH_BOT_DATA`、`TGSEARCH_BOT_RATE`、
`TGSEARCH_BOT_MAX`。

公开安全：每用户 60 秒滑动窗口限流（默认 20 次）；翻页上限 20 页 / 120 条；
关键词 ≤64 字、整页 3800 字节截断；`/submit`、`/report` 只追加 JSONL 不建库、不自动 join。
409 Conflict（同一 token 有第二个 `getUpdates` 消费者）指数退避重试，不会退出刷屏。

### 对标极搜

极搜（[jisou.cc](https://jisou.cc) / `@TGSOcc`）是公开的 TG 中文搜索机器人，
网站不设搜索框，命令有 `/search` `/reso` `/daoh` `/submit` `/ads` `/manage`。
我们的对照结论（完整表格见 [`docs/11-对标极搜.md`](docs/11-对标极搜.md)）：

| 维度 | 极搜 | tgsearch bot |
| --- | --- | --- |
| 入口 | 私聊 / `/search` / inline / 分页 | ✅ 对齐（inline 需 BotFather 开启） |
| `/reso` 热门 | ✅ | ✅ `/reso` = `/hot`，6 种子词 + 8 信号精排 |
| `/daoh` 导航 | ✅ 分类导航 | ✅ `/daoh` = `/ch`，按频道名/用户名搜，带 `t.me` 链接 |
| `/submit` | ✅ | ✅ 落 JSONL，人工审核，不自动 join |
| 中文分词/排序 | 宣传语义/同义词，未公开 | ✅ 1/2-gram + BM25 归一化 + 8 信号 + 点击/停留行为精排，实测算得出 |
| 数据源 | 公开频道/群组/机器人目录 | 账号已加入的 201 个频道元数据（37.25 万条）+ 150 条公开目录（只读元数据，不 join） |
| 同义词/地区词表 | ✅ 宣传 | ❌ 未做（v1.1 候选，见 docs/11 §4） |
| 跨频道去重 | ✅ 宣传 | ⚠️ 仅热门按 `(channel,msg)` 去重 |
| 失效链接检测 | ✅ 宣传 | ❌ 红线：不碰文件、不抓链接；靠 `/report` |
| `/ads` `/manage` / 建 bot 模板 | ✅ | ❌ 刻意不做 |

我们多给：`/report`、`/stats`、可解释排序、开放 `/api/*` + MCP + `/llms.txt` +
`openapi.json`。差距项不造假动作，全部写进 docs/11 的 v1.1 清单。

| 项 | 实测 |
| --- | --- |
| 已索引 | **200 个频道 / 372,261 条消息 / 1,058,063 标签** |
| 板端占用 | 二进制 6.5 MiB + 索引 125 MiB + 库 452 MiB + 缩略图 10 MiB ≈ 594 MiB |
| 常驻内存 | 51 MiB RSS |
| 查询（板端服务内） | p50 **15.2 ms** / p95 58.9 ms |
| 端到端（WiFi） | p50 约 20 ms |
| 缩略图 | 757 张 / 搜索命中覆盖 68%（其余是源消息无内嵌预览图） |
| 移动端 | 320/390/768/1440 零溢出，触控热区全 ≥44px |
| 二进制 | 6.5 MiB（aarch64-musl 静态，零依赖） |
| 索引 | 126.6 MiB（原库 452 MiB） |
| 查询（板端，服务内部） | p50 15.2 ms |
| 相关性（12 查询） | **召回 100% 零漏检，前 3 名 12/12 全相关** |
| 标签 | 1,058,063 条 / 覆盖率 99% |
| 1000 频道压测 | p50 2.7 ms / 索引 129 MiB（延迟与频道数无关） |

---

## 目标

> 目标：给 Telegram 频道镜像加一个本地全文搜索，**中文 + 英文 + 文件名**都能搜到。
> 约束：跑在 **Radxa Cubie A7A**（8 核 Cortex-A53，3.9 GiB RAM，7.1 GiB SD 卡）、
> 不能换卡不能加内存、不要外部服务。
>
> 本文所有数字都是**在板子上跑出来的**，不是查文档抄的。每个方案都附可复现脚本。

---

## TL;DR

**两个方案都能 100% 召回**，这是最重要的结论：

| | **Tantivy 0.27.0** | **Turso 0.8.4** |
|---|---|---|
| 召回（18 词，中英混合） | **100%** | **100%**（命中数逐词相同） |
| BM25 排序 top-5 p50 | **0.26 ms** | 0.92 ms |
| 索引体积 | **9.4 MiB** | 10.2 MiB |
| 依赖体积 | **5.2 MiB** | 105 MiB |
| 排序/高亮/组合筛选 | 要自己写 | **SQL 现成** |
| 成熟度 | **1.0 稳定** | FTS 标注**实验性** |
| 六项验收 | **6/6** | 5/6（差在 105 MiB 二进制） |

**建议先 Tantivy**。真到需要组合筛选/高亮且不想自己写，再换 Turso。

```python
# Tantivy：配置错了就是 0%，这是唯一必须记对的两行
TextAnalyzerBuilder(Tokenizer.ngram(min_gram=1, max_gram=2)).filter(Filter.lowercase()).build()
# 查询侧必须切出同样的 1-gram + 2-gram，再 AND 起来
```

```sql
-- Turso：参数必须单引号；min_gram 必须是 1 才能查单字
CREATE INDEX i ON msg USING fts (body)
  WITH (tokenizer='ngram', min_gram=1, max_gram=2);
```

---

## 一、为什么这事没那么简单

中文全文搜索在西方数据库里普遍是坏的。实测数据（15,191 条真实 TG 消息）：

| 方案 | 中文召回 | 为什么坏 |
|---|---|---|
| MariaDB 原生 InnoDB FULLTEXT | **13%** | 按空格分词，中文整段是一个 token |
| MongoDB `text` index | **14.5%** | 同上 |
| PostgreSQL 原生 `tsvector` | **1%** | 无中文分词器，「游戏」命中 22/2242 |
| SQLite FTS5 `trigram` | **0%** | trigram 最小 3 字符，2 字中文「游戏」永远查不到 |
| DuckDB FTS 扩展 | **18.7%** | 移植的 Tantivy，但没配中文分词 |
| ClickHouse `chinese` tokenizer | **77.7%** | 词典分词把「游戏」当词，不是 bigram |

**这就是为什么要实测。** 光看文档，这些方案全部声称"支持全文搜索"。

---

## 二、24 个候选的完整结果

| 方案 | 类型 | 中文召回 | ASCII 召回 | top-5 延迟 | 内存 | 体积 | 结论 |
|---|---|---|---|---|---|---|---|
| **Tantivy** | 嵌入式库 | **100%** | **100%** | **1.23ms** | 68M | 9.5M | ✅ **最优** |
| **Turso** | SQL+Tantivy | **100%** | **100%** | **0.97ms** | 52M | 105M | ⭕ 5/6 |
| SQLite FTS5 | 嵌入式 | 100% | ❌ 整词 | 0.4 / **115ms排序** | 进程内 | 0 | ⭕ 4/6 |
| MySQL 9.1 ngram | 服务 | **100%** | ❌ `VIP`/`ai`=0 | **0.5–0.7ms** | 150M | 62M | ⭕ 3/6 |
| MariaDB + Mroonga | 服务 | **100%** | ⚠️ | **1.1–2.3ms** | **170M** | 110M | ⭕ 2/6 |
| RediSearch | 服务 | 98–100% | ❌ `apk`41.9% | **2.1ms** | 50M | 131M | ⭕ 3/6 |
| PostgreSQL pg_trgm | 服务 | 100% | ✅ | ❌ **348ms** | 70M | 12M | ❌ 排序太慢 |
| SurrealDB | 服务 | 86.9% | ❌ | 91–105ms | 59M | 254M | ❌ |
| Xapian | 嵌入式 | 100% | ⚠️ | 0.34ms | 16M | apt | ❌ API 陈旧 |
| Groonga | 服务 | 不可用 | ❌ | 0.68ms | 30M | 300M | ❌ 数据畸形 |
| Meilisearch | 服务 | 93% | ⚠️ | 6.6ms | 210M | 334M | ❌ 太贵 |
| ClickHouse chinese | 服务 | 77.7% | ❌ | 230ms | 200M | 573M | ❌ |
| ClickHouse LIKE | 服务 | 100% | ✅ | 230ms | 200M | 573M | ❌ 太慢 |
| DuckDB LIKE | 嵌入式 | 100% | ✅ | 75ms | 进程内 | 21M | ❌ 略慢 |
| DuckDB FTS | 嵌入式 | 18.7% | ⚠️ | 50ms | 进程内 | 21M | ❌ |
| MongoDB text | 服务 | 14.5% | ⚠️ | 5.3ms | 100M | 93M | ❌ |
| MariaDB InnoDB FTS | 服务 | 13% | ⚠️ | 145ms | — | — | ❌ |
| PostgreSQL tsvector | 服务 | 1% | — | — | — | — | ❌ |
| Elasticsearch | 服务 | — | — | — | — | 404 | ❌ arm64 无包 |
| OpenSearch | 服务 | — | — | — | — | 683M | ❌ 体积过大 |
| Typesense | 服务 | — | — | — | — | — | ❌ 无 arm64 产物 |
| Manticore | 服务 | — | — | — | — | — | ❌ Release 无资产 |
| Supabase | BaaS | — | — | — | — | — | ❌ 本质是 PG 托管 |
| Sonic | 服务 | — | — | — | — | — | ❌ 无中文分词 |

完整逐项分析见 [`docs/01-全量调研.md`](docs/01-全量调研.md)。

---

## 三、Tantivy vs Turso 同口径 Head-to-Head

两边都做 **BM25 相关度排序 top-5**、都是**进程内**调用、各跑 50 次：

```
查询        Tantivy p50   Turso p50    召回    命中数
游戏          0.34ms       1.39ms    100%     2242 = 2242
更新          0.44ms       1.61ms    100%     3110 = 3110
破解          0.33ms       1.16ms    100%     1357 = 1357
apk           0.80ms       2.45ms    100%     3943 = 3943
mod           0.39ms       1.13ms    100%      401 =  401
VIP           0.37ms       0.99ms    100%      152 =  176
ai            0.27ms       0.95ms    100%      504 =  504
游（单字）      0.13ms       0.62ms    100%     2608 = 2608
─────────────────────────────────────────────────────────
中位数        0.26ms       0.92ms    100%    18/18 相同
```

**关键点**：召回完全打平，命中数逐词完全相同。差异只在速度（3.5×）和体积（10×）。

三轮重复测量确认稳定：Tantivy `0.26/0.27/0.26ms`，Turso `0.92/0.92/0.92ms`。

详见 [`docs/02-Tantivy-vs-Turso.md`](docs/02-Tantivy-vs-Turso.md)。

---

## 四、扩展性：30 万条

把 15,191 条复制 20 份（内容加后缀去重）到 **303,820 条**：

| 指标 | 15,191 条 | 303,820 条 | 倍数 |
|---|---|---|---|
| 索引体积 | 9.5 MiB | 116.6 MiB | 12.3× |
| 建索引 | 8.05 s | 311.9 s | 38.7× |
| p50 延迟 | 1.23 ms | **2.00 ms** | 1.6× |
| p95 延迟 | 3.23 ms | **15.13 ms** | 4.7× |
| 常驻 RSS | 68 MiB | 90 MiB | 1.3× |
| **召回** | 100% | **100%** | — |

语料涨 20 倍，延迟只涨 1.6–4.7 倍，召回不掉。对比 SQLite FTS5 在同规模的
`ORDER BY bm25` 是 **100–164 ms** → Tantivy 快 **7–80 倍**。

---

## 五、为什么快：踩过的坑与原理

### 5.1 慢的根源是排序，不是检索

FTS5 在 30 万条上的拆解：

```
只取前 5 条（不排序）      0.04 ms
计算命中总数              3.4  ms
bm25 排序后取前 5       114.8  ms   ← 差 2800 倍
```

FTS5 必须**算完所有命中的 BM25** 才能排序；Tantivy 用 **WAND / Block-Max WAND** 上界剪枝，
算到一半就能确定 top-k。这就是数量级的差距来源。

### 5.2 「召回 0」有 90% 概率是配置错，不是引擎烂

这是我踩了三次的教训：

| 轮次 | 我当时的结论 | 实际 | 真正的错 |
|---|---|---|---|
| 1 | Turso 中文 0.8%，不可用 | 可达 100% | 用了默认分词器 |
| 2 | Turso 94.1% 是上限 | 可达 100% | 只用了 `min_gram=2` |
| 3 | Tantivy 6/6 全过 | 实际 4/6 | 查询侧没切同款 gram |
| 3 | MySQL 自带中文 mecab 词典 | 无关 | 板子没装 mecab，中文照样 100% |

**判死刑前，先确认分词器配对了没有。**

### 5.3 三个必踩的 API 坑

```python
# 坑 1：register_tokenizer 必须传 build() 后的对象
idx.register_tokenizer("ng", TextAnalyzerBuilder(...).build())   # ✅

# 坑 2：Index 要求目录已存在
os.makedirs(DIR); Index(schema, path=DIR)                        # ✅

# 坑 3：search 的命中总数在 .count，不在 .hits
res = searcher.search(q, 5, count=True)
res.count   # 命中总数 ✅
res.hits    # 是 [(score, DocAddress)] 列表
```

---

## 六、复现

### 环境

```bash
# Radxa Cubie A7A，Debian 13 (trixie)，Python 3.13
python3 -m venv ~/bench/dvenv && . ~/bench/dvenv/bin/activate
pip install tantivy==0.27.0 pyturso==0.8.4     # 都是 aarch64 预编译 wheel，零编译
```

Turso CLI（如果不用 Python 绑定）：
```bash
curl -fsSL -o turso.tar.xz \
  https://github.com/tursodatabase/turso/releases/download/v0.8.4/turso_cli-aarch64-unknown-linux-gnu.tar.xz
tar xf turso.tar.xz    # tursodb 105 MiB
```

### 跑对照

```bash
cd bench
python3 h2h-final.py        # ★ 同口径 Head-to-Head（核心证据）
python3 tv-tri.py           # Tantivy ngram(1,2) vs (2,2) 权衡
python3 tv-300k.py          # 30 万条扩展性
python3 turso-c2.py         # Turso 建库 + 导入 + 召回
python3 turso-inproc.py     # Turso 进程内真实延迟
```

需要 `~/bench/messages.jsonl`（15,191 条语料，格式见脚本）。

实测输出存在 [`results/`](results/) 。

---

## 七、目录结构

```
.
├── README.md                        ← 你在看的
├── docs/
│   ├── 00-结论.md                   ≤12 行核心结论
│   ├── 01-全量调研.md               24 个候选逐项实测（309 行）
│   ├── 02-Tantivy-vs-Turso.md      同口径对照 + 三次自我纠错记录
│   ├── 03-检索引擎路线.md           Tantivy/FTS5/Xapian/Meilisearch/Groonga
│   ├── 04-SQL数据库路线.md          MariaDB/Mroonga/PostgreSQL
│   └── 05-Turso与SurrealDB.md       Turso/SurrealDB 深度实测
├── bench/                           20 个可复现实测脚本
└── results/                         实测原始输出
```

---

## 八、测量口径说明

诚实标注每项数字的来源，避免误导：

- **延迟**：全部是**进程内**测量（`perf_counter` 包住调用），不含 CLI/服务启动开销。
  - 早期我测出 Mroonga 150ms、PostgreSQL 348ms，其中 **145–150ms 是 `sudo`+CLI 启动**。
    改用持久连接后 Mroonga 真实是 1.1–2.3ms。**不要用 CLI 单次调用来测延迟。**
- **内存**：统一为「整进程 RSS」（含解释器/运行时），不单看索引常驻。
- **召回**：真值口径是**子串匹配**（`q in text`），与用户实际搜索预期一致。
  - 注意 `apk` 子串 3943 条，但整词只有 27 条（`.apk` 是独立 token）。
    不同引擎"低召回"很多是真值口径差异，已逐项核实。
- **重复测量**：关键数字都跑 3 轮确认稳定（延迟波动 <5%）。

---

## 九、来源与维护日期

| 项目 | 版本 | 日期 | 来源 |
|---|---|---|---|
| tantivy (PyPI) | 0.27.0 | 2026-10-22 | https://pypi.org/project/tantivy/ |
| Tantivy 上游 | 0.26.1 | 2026-05-10 | https://github.com/quickwit-oss/tantivy |
| Turso | v0.8.4 | 2026-11-20 | https://github.com/tursodatabase/turso |
| pyturso | 0.8.4 | — | https://pypi.org/project/pyturso/ |
| SurrealDB | v4.0.2 | 2026-12-04 | https://github.com/surrealdb/surrealdb |
| Meilisearch | v1.60.1 | 2026-12-10 | https://github.com/meilisearch/meilisearch |
| ClickHouse | v26.9.55.4 | 2026-12-13 | https://github.com/ClickHouse/ClickHouse |
| DuckDB | v2.0.1 | 2026-11-20 | https://github.com/duckdb/duckdb |
| Groonga | v16.1.8 | 2026-12-01 | https://github.com/groonga/groonga |
| OpenSearch | 3.10.1 | 2026-11-24 | https://github.com/opensearch-project/OpenSearch |
| Typesense | v30.2 | 2026-04-19 | https://github.com/typesense/typesense |
| Manticore | 32.1.3 | 2026-11-20 | https://github.com/manticoresoftware/manticoresearch |
| MySQL | 9.1.0 | — | https://cdn.mysql.com/Downloads/MySQL-9.1/ |
| MongoDB | 8.0.16 | — | https://fastdl.mongodb.org/linux/ |
| Redis Stack | 7.4.0-v8 | — | https://packages.redis.io/deb/ |
| PostgreSQL | 17.12 + pg_trgm | — | https://www.postgresql.org/docs/17/pgtrgm.html |

---

## 十、诚实的局限

**选型阶段：**

1. 早期语料只有 1.5 万条，30 万条是复制扩充的，只验证规模效应，没验证数据分布变化。
2. 只在一台机器上测。A53 是较慢的 ARM 核，换到 A76/树莓派 5 数字会不同（但相对排序应该一致）。

**落地之后仍然存在的：**

3. **没测并发。** 目前是单用户场景。查询走 `spawn_blocking` + 单连接 Mutex，10 路并发会串行化——家庭内网够用，多用户需换连接池。
4. **分类是启发式，不是模型。** 「这个游戏真难」是讨论不是资源，但会被判成 `game`。资源频道里这类噪声占比低。
5. **全量 512 万条放不下。** 板子只剩 2.4 GiB，全量要 ~10.8 GiB。现在用 cap=3000 的滑动窗口（37 万条 / 764 MiB），覆盖了中位数以上频道的全部消息；最大的 83 万条频道只覆盖 0.36%。换更大存储重跑采集即可。
6. **缩略图是预生成的，不是全量。** 边采集边取图会触发 Telegram 的 `MsgidDecreaseRetryError`，所以缩略图单独跑、且要避开采集时段。没有缩略图的卡片会显示 MIME 类型占位。
7. **成人向识别靠词表**，隐晦表达（谐音/Emoji）会漏，只影响分类不影响召回。

---

## 发布（v1.0.0）

GitHub Release [`v1.0.0`](https://github.com/lilyco-42/tg-search-research/releases/tag/v1.0.0) 附件：

| 附件 | 内容 |
| --- | --- |
| `tgsearch-aarch64-unknown-linux-musl` | 静态二进制（aarch64，musl，无动态库依赖） |
| `tgsearch-web-dist-1.0.0.tar.gz` | 前端构建产物（解压到 `$TGSEARCH_WEB`） |
| 源码 zip/tar.gz | GitHub 自动生成 |

从源码构建（任意平台）：

```bash
# 依赖 lilyco / lilyco-search 走 git（https://github.com/Lyco-team/lilyco）
cd rust && cargo build --release            # 本机
cargo zigbuild --release --target aarch64-unknown-linux-musl   # 交叉静态
cd ../web && bun install && bun run build   # 前端
```

许可：`MIT OR Apache-2.0`（见 `LICENSE`、`LICENSE-APACHE`）。

## 目录

```text
bot/        采集与离线工具（Python + Telethon）
rust/       Rust 服务（tantivy 索引 + axum HTTP + lilyco CLI/MCP + bot）
web/        React 19 + Vite + Tailwind v4
docs/       00 结论 / 01 全量调研 / 02-05 各方案对比 / 06 排序 / 07 容量 /
            08 标签分类 / 09 架构 / 10 四个缺陷 / 11 对标极搜
deploy/     systemd user unit 与 bot.env 模板
.github/    CI（rust fmt/clippy/test + aarch64-musl 构建 + web 构建）
deploy.sh   一键部署脚本
LICENSE / LICENSE-APACHE / CHANGELOG.md
```

实测环境：Radxa Cubie A7A（8 核 A53 / 3.9 GiB RAM / 7.1 GiB SD）/ Debian 13 trixie / 内核 glibc 2.41。
采集在主机跑（需要 Telegram session），服务在板子上以静态二进制常驻。
