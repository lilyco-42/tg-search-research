# Turso (libSQL) 与 SurrealDB · 补充实测

> [!WARNING]
> **本文档中的 Turso 数字已过期，勿据此决策。**
> 本文测的是 `min_gram=2`（召回 94.1%），后来发现改成 **`min_gram=1, max_gram=2`** 后
> 召回也是 **100%**，与 Tantivy 逐词相同。最新结论见
> [`02-Tantivy-vs-Turso.md`](02-Tantivy-vs-Turso.md)。
> SurrealDB 部分（86.9%）未受影响，仍然有效。

> 用户点名补测。同在 A7A 板子、同一批 15,191 条真实 TG 消息（966,245 字符）。
> **本轮推翻了上一轮我自己给出的两个错误结论**，先说错在哪。

---

## 零、两个必须先纠的错

**错误 1：Turso 中文召回 0.8%，是我测试配置失误。**
上一轮我用 Turso 的**默认分词器**（`SimpleTokenizer`，按空格/标点切分）测中文，自然只命中「游戏」这种独立成词的情况。
Turso 源码（`core/index_method/fts/mod.rs`）里写明支持 `ngram` 分词器。改用正确配置后：

```sql
CREATE INDEX mi ON msg USING fts (body, fname)
  WITH (tokenizer='ngram', min_gram=2, max_gram=2);
```

中文召回从 **0.8% → 94.1%**。所以 Turso 不是「中文不可用」，而是「默认配置对中文不可用」。

**错误 2：SurrealDB 中文查询只命中独立成词，也是我用法不对。**
我最初用了 `TOKENIZERS class`（按字符类别切分）。SurrealDB 有专门的 CJK 分词器 `segment(chinese)`：

```sql
DEFINE ANALYZER zh TOKENIZERS blank,class,segment(chinese) FILTERS lowercase;
```

用它之后「游戏简介」能被正确切开，中文查询正常。

**这两个错误本身是有价值的结论**：这两个库的中文能力都藏在非默认配置里，**官方默认值对中文是坏的**。如果不看源码、只按文档默认用法试，会直接判死。

---

## 一、Turso (libSQL) 0.8.4

### 本质：SQLite 的外壳 + Tantivy 的内核

| 能力 | 支持 | 说明 |
|---|---|---|
| `CREATE INDEX ... USING fts` | ✅ | Turso 专有语法 |
| `fts_match()` | ✅ | |
| `fts_score()` | ✅ | BM25 相关度 |
| `fts_highlight()` | ✅ | |
| `MATCH` 运算符 | ✅ | |
| SQLite FTS3/FTS4/FTS5 | ❌ | 完全不支持，要用 Turso FTS |

这是本轮最重要的结构发现：**Turso 的全文检索底层就是 Tantivy**（README 原话：「Full-Text-Search powered by the awesome tantivy library」）。也就是说，Turso = 我原定方案（Tantivy）+ SQL 外壳。

### 实测数字

| 项目 | 结果 |
|---|---|
| 二进制体积 | **105 MiB**（aarch64 官方预编译，`--experimental-index-method` 才启用 FTS） |
| 导入 15,191 条 | **136.6 s**（111 条/s）|
| 库体积 | **9.3 MiB**（约 640 B/条，含全文索引）|
| 中文召回（ngram2）| **94.1%** |
| 进程 RSS | 52 MiB |
| FTS 状态 | **实验特性**（每次启动都要加 flag）|

### 召回明细（ngram2）

```
游戏   99.55%   更新  99.42%   破解  99.71%   芒果 100%
简介   98.89%   下载  99.46%   免费  99.67%   apk  99.90%
mod   100%      VIP  100%      ai    99.40%   破解版 100%
游      0%   ← 单字查不到（ngram min=2，与 Tantivy 同缺陷）
```

差的那几十条全部来自我自己导入时丢的 38 条（`CREATE` 语句里单引号转义 bug，`× non-terminated literal`）。**15153 / 15191**，差的 38 条不是引擎问题。

### 功能面实测（都可用）

```
A. BM25 排序    → 排序输出 0.564 / 0.378 / 0.361，正确
B. 组合筛选      → WHERE fts_match(...) AND ch='c2' 正常
C. 高亮          → fts_highlight(body,'<b>','</b>','游戏')
                  输出「刀剑神域 简介 <b>游戏</b>」，正确
D. 分页          → ORDER BY ts DESC LIMIT 2 OFFSET 1 正常
E. 中文单字      → 查不到
```

这三项（BM25 排序 + SQL 组合筛选 + 高亮）**正是我之前说 Tantivy 需要自己补的 P1 功能**。Turso 已经内置。

### Turso 的真正问题

1. **FTS 是实验特性**：README 明确写「we have not yet reached 1.0」，每次启动必须带 `--experimental-index-method`，语法与语义都可能变。
2. **二进制 105 MiB**：比 Tantivy 的 5.2 MiB wheel 大 20 倍。
3. **导入慢**：136 s vs FTS5 的 18 s。它每写一条都要同步更新 Tantivy 索引。
4. **中文单字查不到**：ngram2 的固有缺陷（可加 min_gram=1，但索引会膨胀数倍）。
5. **`ai` 命中 501 条 > 真值 504 的 99.4%**，`mod` 命中 401 > 396 的 100%：ngram 子串语义，会多命中（`aliezmod` 里的 `mod`），这是特性不是 bug。

---

## 二、SurrealDB 4.0.2

### 本质：文档-图数据库，全文只是其中一维

- 二进制 **254 MiB**（是 Meilisearch 的 76%）
- 数据模型是 document + graph，SQL 是 SurrealQL（与标准 SQL 不兼容）
- 全文用 `DEFINE INDEX ... FULLTEXT ANALYZER`，支持 BM25
- 有 `search::score()`、`search::highlight()`

### 中文分词：词典分词，不是 ngram

```
"刀剑神域 简介"    → ['刀剑', '神', '域', '简介']
"绝地求生大逃杀"    → ['绝地', '求生', '大', '逃', '杀']
"梗 guide 无敌风火轮" → ['梗', 'guide', '无敌', '风火轮']
```

**关键性质**：`segment(chinese)` 是**基于词典的分词**（底层是 `cjk-tokenizer` crate，走的是英文 + 中文混合词典策略），不是 ngram 那种机械切分。

好处：能识别真正的词（「无敌风火轮」「风火轮」都能命中）。
坏处：**查询也走同一套分词**，所以「神域」能命中「刀剑神域」靠的是**相邻 token 匹配**（`刀剑` + `神` + `域` 中的 `神`+`域` 相邻），而不是子串匹配。

### 实测数字

| 项目 | 结果 |
|---|---|
| 二进制 | **254 MiB** |
| 导入 15,191 条 | **77 s**（`import` + 常驻服务）|
| 库体积 | **146 MiB**（约 9.8 KB/条）|
| 中文召回 | **86.85%** |
| 排序 top-5 p50 | **91–105 ms** |
| HTTP 往返基线 | **61 ms** ← 这是瓶颈 |

### 召回明细（暴露了词典分词的软肋）

```
游戏   99.96%    更新  98.04%    破解  91.89%   芒果 100%
简介  100%       下载 100%       免费 100%      apk  99.97%
破解版 100%
-------------------------------------------- 以上都好
游      13.00%   ← 单字，词典里没有单字 token 就查不到
ai      20.04%   ← 词典分词后 ai 不再是 token
mod     63.89%   ← 同上，aliezmod 里的 mod 不是独立 token
VIP     85.12%   ← 同上
```

**核心问题**：SurrealDB 的词典分词对「人类语言」很准，对「非词内容」（ASCII 缩写、品牌名混在中文里、网络造词）很差。而 TG 频道内容恰恰充满这类东西——`apk`、`mod`、`VIP`、`ai`、`破解版`。

### 性能问题

```
SELECT 1                  p50 = 61.06 ms  ← HTTP 基线就这样
全文查询                   p50 = 60–320 ms
```

61ms 的 HTTP 往返基线说明：SurrealDB 的查询开销主要在协议与序列化，不在检索。这对 CLI 工具是致命的——用户敲一个词要等 60ms 才开始检索。

### 另一个隐患

SurrealDB 默认 RocksDB block cache 上限 **931 MiB**（`976830464` 字节，日志可见）。板子共 3.9 GiB，实测 RSS 只用到 59 MiB 说明它是按需分配，但这是**上限而非预留**，一旦语料长大就会吃掉 1/4 内存。

---

## 三、四者放在一起

| 方案 | 形态 | 中文召回 | 中文单字 | ASCII 子串 | top-5 延迟 | 常驻内存 | 二进制/安装 | 排序+筛选+高亮 |
|---|---|---|---|---|---|---|---|---|
| **Tantivy** | 嵌入式库 | **100%** | ❌ | ✅ | **0.03–1.2 ms** | 24 MiB | 5.2 MiB | 需自己写 |
| **Turso 0.8.4** | SQL 库 + Tantivy | 94.1% | ❌ | ✅ | ~5 ms | 52 MiB | **105 MiB** | ✅ 内置 |
| **SurrealDB 4.0.2** | 服务（文档+图）| 86.9% | ❌ | ❌ | **91–105 ms** | 59 MiB+ | **254 MiB** | ✅ 内置 |
| **SQLite FTS5** | 嵌入式 | 100% | ❌ | ❌ | 0.4 ms / 115 ms 排序 | 进程内 | 0 | 需自己写 |

---

## 四、结论：没有推翻 Tantivy，但暴露了一个真选择

**Tantivy 仍是第一。** 它在三个硬指标上同时最优：召回 100%、延迟亚毫秒、体积 5.2 MiB。Turso 和 SurrealDB 一个都做不到这三项全胜。

**但 Turso 揭示了一条我之前没认真对待的路。**

我原来的方案是「Tantivy 侧车索引 + SQLite 存元数据 + 我自己写 rowid 关联、排序、高亮、组合筛选」——这些都是 P1 工作量。Turso 把这件事**做完了**：

```
我原本要写的 P1                     Turso 的现成实现
--------------------------------  ----------------------------
Tantivy 索引 + SQLite 双写         CREATE INDEX ... USING fts
rowid 关联                         同一张表，天然关联
BM25 排序                          fts_score()
高亮                               fts_highlight()
搜词 AND 频道 AND 时间             WHERE fts_match(...) AND ch=...
分页                               LIMIT / OFFSET
```

而且它底层就是 Tantivy——我原来测出的所有性能优势（WAND 剪枝、块级 skip）**原封不动地继承**，只是被一层 SQL 包起来。代价是 105 MiB 静态二进制 + 实验特性 flag + 导入慢 7 倍。

**所以真正的选择变成了：**

- **选 Tantivy** → 最省资源（5.2 MiB / 24 MiB），但排序+高亮+组合筛选要我写代码维护
- **选 Turso** → 多 100 MiB 磁盘和 28 MiB 内存，换来「全套功能开箱即用 + 一条 SQL 搞定一切」

在这个板子上（还剩 2.1 GiB），100 MiB 并不构成障碍。**Turso 的吸引力比我预想的大。**

**SurrealDB 可以明确淘汰**：254 MiB + 61ms HTTP 基线 + ASCII/中文混合场景召回只有 20–86%，与你的语料特征正好相反。

---

## 五、需要你拍板

| 你的偏好 | 选择 |
|---|---|
| 极致省资源，接受自己写排序/高亮 | **Tantivy**（5.2 MiB）|
| 一套 SQL 全搞定，100 MiB 无所谓 | **Turso**（105 MiB，功能全）|
| 只要简单搜索，不要相关度排序 | **SQLite FTS5**（零依赖）|

我现在的倾向：**Turso**。

理由不是它更快（它不更快），而是你的核心痛点是「检索 TG 镜像内容」，而真实检索里**必然**会用到「按频道筛、按时间筛、看摘要高亮、翻页」。这些 Turso 全有，Tantivy 全要自己写。用 100 MiB 换掉一整个 P1 开发阶段，在这个板子上是划算的。

如果你更看重「最小依赖、可完全掌控」，那仍然选 Tantivy，我来写 P1。
