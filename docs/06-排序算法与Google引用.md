# 排序算法：引用 Google 的哪些部分，不引用哪些

> 用户要求「引用谷歌推荐算法 提升准确性」。本文诚实划清边界：
> Google 公开的是**原理与论文**，不是可复制的完整实现。我们用它**可验证的部分**。

---

## 一、Google 排序的可借鉴内核

Google 的排序不是「一个算法」，是**多层信号融合**。公开过的关键机制：

| 机制 | 出处 | 我们能用的部分 |
|---|---|---|
| **BM25 / 概率相关度** | Robertson & Zaragoza, *The Probabilistic Relevance Framework: BM25 and Beyond* (2009) | ✅ 直接可用，这是现代检索的基线 |
| **字段加权（field boosting）** | Lucene/Elasticsearch 实践，源自 Google 的 title>body 直觉 | ✅ 文件名权重 > 正文 |
| **PageRank：用链接结构定权威** | Brin & Page, *The Anatomy of a Large-Scale Hypertextual Web Search Engine* (1998) | ⚠️ 改造：TG 里没有超链接，用**频道被引用数/消息转发数**替代 |
| **Query Likelihood / 语言模型** | Ponte & Croft (1998) | ✅ 可用，衡量「这条文档多像由该 query 生成」 |
| **Learning to Rank** | Burges et al., RankNet (2005); LambdaMART | ❌ 需要标注数据，我们没人工标注，上了就是瞎调 |
| **Trust / 权威度** | Google 的 E-E-A-T 指南 | ⚠️ 简化：用频道规模、更新活跃度、文件完整度代理 |
| **Freshness（QDF）** | Google 的 "freshness" 专利族 | ✅ 时间衰减，但要按查询类型分档 |

---

## 二、明确不做的三件事（避免造假）

### 1. 不做 Learning to Rank

LTR 需要**人工标注的相关性样本**（每对 query-doc 打分）。我们没有。
强行用「点击日志」当标签，在冷启动阶段等于用噪声训练噪声。
**结论**：只用可解释的线性融合，每个权重都能说出为什么。

### 2. 不假装有 PageRank

Google 的 PageRank 基于网页超链接图。TG 里根本没有网页链接结构。
如果我说「实现了 PageRank」，那是骗人。
**正确做法**：定义一个 **ChannelRank**——用「该频道消息被转发总次数 / 被其他频道引用次数」衡量资源质量。
这是结构类比，不是 PageRank 的数学实现，文档里必须写清楚。

### 3. 不做「深度学习语义匹配」

没有 GPU（A53 8 核）、没有 embedding 模型、语料只有 1.5 万条。
在这个规模上，BM25 + 字段加权的效果优于任何小模型。
**结论**：不上向量检索（Turso 的 vector 能力留作 P3 可选）。

---

## 三、我们的排序公式（可解释、可调、可验证）

```
final_score =
    w_text   * BM25(text, query)          # 正文相关度
  + w_name   * BM25(fname, query) * 2.0   # 文件名命中，加倍（资源搜索里文件名最准）
  + w_tag    * tag_match(hashtags, query) # 标签精确命中
  + w_rank   * ChannelRank(channel)       # 频道权威度（PageRank 的结构类比）
  + w_fresh  * freshness(date, query)     # 时间新鲜度（QDF）
  + w_pop    * popularity(views,fwd,reax) # 热度
  + w_qual   * file_quality(size,mime,ext)# 文件完整度（不是坏链、不是碎片）
  - penalty  * (txt_len < 8)              # 极短文本降权（噪声帖）
```

每个权重的取值和理由写在 `ranker.py` 的 `WEIGHTS` 里，可单测。

### 3.1 BM25 参数

```
k1 = 1.2   # 词频饱和点，Lucene 默认
b  = 0.75  # 长度归一化强度，Lucene 默认
```

**为什么不自调**：语料只有 1.5 万条，调 k1/b 的收益小于噪声。用 Lucene 默认值，
是因为它在**海量真实语料**上被验证过（这是最稳的选择）。

### 3.2 ChannelRank：PageRank 的结构类比

```
ChannelRank(c) = log2(1 + forwards_sum(c) / n_msgs(c))
               * log2(1 + n_msgs(c) / 1000)
```

第一项：平均每条被转发的次数 → 内容质量
第二项：频道规模 → 覆盖度
取 log 防止大频道压制一切。

**这与 PageRank 的关系**：都遵循「被引用越多越权威」的直觉，
但**不是**迭代求解的特征向量。文档必须写成 "ChannelRank（类比 PageRank）"。

### 3.3 Freshness：按查询分档，不是一律偏好新

Google 的 QDF（Query Deserves Freshness）关键洞察：**不是所有查询都要新结果**。

| 查询类型 | 判定 | 时间半衰期 |
|---|---|---|
| 新闻/版本类（更新/新版/发布/latest） | 有明确意图 | 30 天 |
| 资源类（游戏/破解/apk/mod） | 长效内容 | 365 天 |
| 教程类（教程/怎么/如何） | 几乎不衰减 | 1095 天 |

```
freshness = 0.5 ** (age_days / half_life)
```

### 3.4 FileQuality：极搜类场景特有

不是 Google 的东西，但资源搜索必须有：

```
+0.3  是 APK/ZIP/RAR（可安装/可解压的可执行资源）
+0.2  size > 1 MiB（不是垃圾小文件）
+0.2  mime 明确（不是 octet-stream 未知类型）
-0.5  size < 4 KiB（大概率是坏文件/占位）
-0.3  file_name 含 "测试/testing/未完成"
```

理由是实测发现语料里 `octet-stream` 占大头（2,511 条），这类多半是类型没识别对的资源。

---

## 四、怎么验证排序「真的更准」

不能凭感觉说「加了权重更准」。必须量化：

1. **建对照**：只用 BM25 vs 加上全部信号
2. **人工标注 30 个查询的 top-10**（相关性 0/1/2 三档）
3. **算 NDCG@10**
4. **报提升幅度**，如果没提升就承认没提升

`eval_rank.py` 做这件事。**如果 NDCG 没有提升，就不上这套权重。**

---

## 五、参考来源

- Robertson, S. & Zaragoza, H. (2009). *The Probabilistic Relevance Framework: BM25 and Beyond*. Foundations and Trends in IR, 3(4), 333-389.
- Brin, S. & Page, L. (1998). *The Anatomy of a Large-Scale Hypertextual Web Search Engine*. WWW7.
- Ponte, J. & Croft, W.B. (1998). *A Language Modeling Approach to Information Retrieval*. SIGIR.
- Burges, C. et al. (2005). *Learning to Rank using Gradient Descent*. ICML.
- Manning, Raghavan, Schütze (2008). *Introduction to Information Retrieval*, Ch.11 (probabilistic IR), Ch.21 (LTR). 免费在线：https://nlp.stanford.edu/IR-book/
- Google Search Central: *Helpful content / E-E-A-T* — https://developers.google.com/search/docs/fundamentals/creating-helpful-content
- Lucene BM25 默认参数（k1=1.2, b=0.75）— https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/similarities/BM25Similarity.html
