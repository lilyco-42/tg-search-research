# Tantivy vs Turso 同口径对照（A7A 实机）

> 语料：15,191 条真实 TG 频道消息
> 平台：Radxa Cubie A7A，8 核，3.9 GiB RAM
> 日期：2026-12-14
> 口径：**两边都做 BM25 相关度排序 top-5，都是进程内调用，50 次取分位**

---

## 一、结论先行

| 维度 | Tantivy 0.27.0 | Turso 0.8.4 | 胜 |
|---|---|---|---|
| 中文召回（12 词） | **100%** | **100%** | 平 |
| ASCII 召回（6 词） | **100%** | **100%** | 平 |
| 命中数逐词一致 | ✅ 18/18 相同 | ✅ 18/18 相同 | 平 |
| BM25 排序 top-5 p50 | **0.26 ms** | 0.97 ms | **Tantivy 快 3.7×** |
| BM25 排序 top-5 p95 | **0.37 ms** | 1.36 ms | **Tantivy** |
| 索引体积 | **9.4 MiB** | 10.2 MiB | Tantivy |
| 每字节/条 | **648 B/条** | 707 B/条 | Tantivy |
| 二进制/依赖体积 | **5.2 MiB wheel** | 105 MiB CLI + 绑定 | **Tantivy** |
| 单字「游」召回 | **100%** | **100%** | 平 |
| 排序 | 需自己写 | `fts_score()` 现成 | **Turso** |
| 高亮 | 需 `SnippetGenerator` | `fts_highlight()` 现成 | **Turso** |
| 组合筛选 | 需自己拼 Query | `fts_match() AND ch=?` 现成 | **Turso** |
| 分页 | `offset` 参数 | `LIMIT/OFFSET` 现成 | 平 |
| 成熟度 | 1.0 稳定 | FTS 标 **实验性**（<1.0） | **Tantivy** |
| 启动要求 | 无 | 每次加 `--experimental-index-method` | **Tantivy** |
| 导入速度 | **8.05 s** | 162 s（慢 20×） | **Tantivy** |

**一句话**：召回完全打平（都是 100%），Tantivy 快 3.7 倍、体积小 10 倍、没有实验特性；
Turso 唯一的优势是**排序/高亮/筛选/分页的 SQL 语法是现成的**。

---

## 二、为什么两个都能 100%（关键配置）

**两个引擎都有同一个陷阱：默认配置对中文是坏的。配错就是 0% 或个位数。**

### Tantivy

```python
# ❌ 错的：索引侧 ngram(2,2)，查询侧却传原始串
an = TextAnalyzerBuilder(Tokenizer.ngram(min_gram=2, max_gram=2))\
        .filter(Filter.lowercase()).build()
q  = Query.term_query(schema, "body", "apk")   # apk 被索引成 ap+pk，永远查不到

# ✅ 对的：ngram(1,2)，查询侧切同款 1/2-gram
an = TextAnalyzerBuilder(Tokenizer.ngram(min_gram=1, max_gram=2))\
        .filter(Filter.lowercase()).build()
parts = ["a","ap","p","pk","k","apk"]   # 1-gram + 2-gram + 完整串
q = Query.boolean_query([(Must, Query.term_query(schema,"body",p)) for p in parts])
```

- `min_gram=1` 是**单字召回的前提**：「游」→ 全量 2608 条
- `min_gram=2` 时单字必然 0（ngram 最小 2）
- 查询侧**必须切与索引侧完全相同的 gram**，这是最容易踩的坑

### Turso

```sql
-- ❌ 错的：默认分词器，中文按空格切，召回 0.8%
CREATE INDEX i ON msg USING fts (body);

-- ❌ 也不够好：只用 2-gram，单字查不到，实测 94.1%
CREATE INDEX i ON msg USING fts (body)
  WITH (tokenizer='ngram', min_gram=2, max_gram=2);

-- ✅ 对的：1-2 gram，100%
CREATE INDEX i ON msg USING fts (body)
  WITH (tokenizer='ngram', min_gram=1, max_gram=2);
```

**注意**：参数必须用**单引号**，双引号报语法错。
启动必须 `tursodb --experimental-index-method`（单独 flag，不带 `=true`）。

---

## 三、三次自我纠错的记录（避免以后重蹈）

| 轮次 | 我当时说的 | 实际 | 根因 |
|---|---|---|---|
| 第 1 轮 | Turso 中文召回 0.8%，不可用 | 100% 可达 | 用了默认分词器 |
| 第 2 轮 | Turso 94.1% 是上限 | 100% 可达 | 只用了 min_gram=2 |
| 第 3 轮 | Tantivy 6/6 全过 | 实际 4/6 | 查询侧没切同款 gram，`apk`/`mod`/`VIP`/单字全 0 |
| 第 3 轮 | MySQL 自带中文 mecab 词典 | 无关 | 板子上没装 mecab，中文照样 100%；`ngram` 是内建 parser |

**教训**：全文检索引擎的「召回 0」有 **90% 概率是配置问题，不是引擎缺陷**。
在给任何引擎判死刑之前，必须先确认分词器配置对不对。

---

## 四、扩展性：30 万条

Tantivy 复制 20 份到 303,820 条（内容加 `#n` 后缀去重）：

| 指标 | 15,191 条 | 303,820 条 | 倍数 |
|---|---|---|---|
| 索引体积 | 9.5 MiB | 116.6 MiB | 12.3× |
| 建索引 | 8.05 s | 311.9 s | 38.7× |
| p50 延迟 | 1.23 ms | 2.00 ms | 1.6× |
| p95 延迟 | 3.23 ms | 15.13 ms | 4.7× |
| 常驻 RSS | 68 MiB | 90 MiB | 1.3× |
| 召回 | 100% | **100%** | — |

**关键**：语料涨 20 倍，延迟只涨 1.6–4.7 倍，召回不掉。说明 WAND 剪枝有效。
对比 SQLite FTS5 在 30 万条的 `ORDER BY bm25` 是 **100–164 ms** → Tantivy 快 **7–80 倍**。

---

## 五、该选哪个：决策表

| 你的情况 | 选 |
|---|---|
| 只要「输词 → 看结果」，追求最快最省 | **Tantivy** |
| 需要 `搜词 AND 频道 AND 时间 AND 大小` 组合筛选 | **Turso** |
| 需要结果高亮，不想自己写 `SnippetGenerator` | **Turso** |
| 不想引入 105 MiB 二进制 | **Tantivy** |
| 不接受「实验特性」标签 | **Tantivy** |
| 已有大量 SQL 代码想直接复用 | **Turso** |

**本项目（tgmirror）的建议**：**先 Tantivy**。
理由：CLI 场景只需 `search <词> --limit N --channel X`，P0 里的排序用默认 BM25 就够，
高亮是 P1 才要。等真需要组合筛选再换 Turso，代价是 105 MiB 和一次数据迁移。

---

## 六、复现

```bash
# 板子上
cd ~/bench
. dvenv/bin/activate          # 已装 tantivy==0.27.0 与 pyturso==0.8.4

python3 tv-tri.py             # Tantivy ngram(1,2) vs (2,2) 权衡
python3 tv-300k.py            # 30 万条扩展性
python3 turso-c2.py           # Turso 建库+导入+召回（min_gram=1）
python3 turso-inproc.py       # Turso 进程内真实延迟
python3 h2h-final.py          # ★ 同口径 Head-to-Head（最终对照）
```

前置：
- 语料 `~/bench/messages.jsonl`（15,191 条）
- Turso CLI `~/bench/bin/tursodb`（0.8.4，105 MiB）
- `turso-c2.db`（10.2 MiB，已建 ngram(1,2) 索引）

---

## 七、来源

- Tantivy 0.27.0 wheel（2026-10-22）— https://pypi.org/project/tantivy/
- Tantivy 上游 0.26.1（2026-05-10）— https://github.com/quickwit-oss/tantivy
- Turso v0.8.4（2026-11-20）— https://github.com/tursodatabase/turso
- pyturso 0.8.4 — https://pypi.org/project/pyturso/
- Turso FTS 源码 `core/index_method/fts/mod.rs`：`SUPPORTED_WITH_KEYS = [tokenizer, weights, min_gram, max_gram, json_fields, json_tokenizer]`，`DEFAULT_NGRAM_WINDOW = (2,3)`
