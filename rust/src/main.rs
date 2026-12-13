//! tgsearch —— 200+ Telegram 频道元数据全文搜索服务。
//!
//! 架构（为什么这么分层）：
//!
//! ```text
//!   collect.py   →  tgsearch.db        （SQLite：采集来的原始元数据）
//!        ↓
//!   tgsearch index  →  tantivy/        （只存 doc key + 可搜字段，不存全文）
//!        ↓
//!   tgsearch serve  →  :8080           （axum HTTP + 内置页面）
//! ```
//!
//! 三个关键取舍：
//!
//! 1. **Tantivy 不 stored 原文**。实测存原文时 1.5 万条要 14.6 MiB，
//!    按 512 万条线性推算是 4.9 GiB，板子只有 1.6 GiB 空闲。正文放 SQLite
//!    （本来就要存），Tantivy 只留 `u64` doc key，索引体积降到 1/5。
//!
//! 2. **中文 1/2-gram 是唯一能覆盖两字词+单字的配置**。FTS5 trigram 对
//!    两字中文命中 0（已实测硬淘汰）。查询侧必须切同款 gram，否则全 0。
//!
//! 3. **精排在 SQLite 侧做**。BM25 给宽召回（200 条），再用 ChromeRank /
//!    新鲜度 / 标签 / 文件质量这 7 个信号重排 —— 每个信号都可解释。

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use anyhow::{anyhow, Context as _};
use axum::extract::{Path as AxPath, Query, State};
use axum::http::{header, StatusCode};
use axum::response::{Html, IntoResponse, Response};
use axum::routing::get;
use axum::{Json, Router};
use rusqlite::{params, Connection, OpenFlags, Row};
use serde::{Deserialize, Serialize};
use tantivy::collector::TopDocs;
use tantivy::query::{BooleanQuery, Occur, TermQuery};
use tantivy::schema::{
    Field, IndexRecordOption, Schema, TextFieldIndexing, TextOptions, Value,
};
use tantivy::tokenizer::{LowerCaser, NgramTokenizer, TextAnalyzer, TokenizerManager};
use tantivy::{doc, Index, IndexWriter, Term};
use tokio::sync::RwLock;

mod cli;

// ============================================================================
// 语料规模常量（实测值，见 docs/08-容量模型.md）
// ============================================================================

/// 每频道采集上限。3000 × 207 = 62 万条上限，实际约 50 万条。
const CAP_PER_CHANNEL: u32 = 3000;

// ============================================================================
// 分词：索引侧与查询侧必须同一套
// ============================================================================

/// 一个「run」= 连续 CJK，或连续 ASCII（含 `_.-/`）。
///
/// 为什么不用 Unicode word boundary：中文没有空格，按空白切分等于整句一个词。
/// 按 CJK/ASCII 分段后各自做 ngram，是唯一同时满足「游戏」两字和「游」单字的切法。
fn runs(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut cur_is_cjk = false;

    fn flush(cur: &mut String, out: &mut Vec<String>) {
        if !cur.is_empty() {
            out.push(std::mem::take(cur));
        }
    }

    for ch in text.chars() {
        let is_cjk = matches!(ch,
            '\u{4e00}'..='\u{9fff}' | '\u{3400}'..='\u{4dbf}' | '\u{f900}'..='\u{faff}');
        let is_ascii_word = ch.is_ascii_alphanumeric()
            || matches!(ch, '_' | '.' | '-' | '/');
        if is_cjk {
            if !cur_is_cjk {
                flush(&mut cur, &mut out);
            }
            cur_is_cjk = true;
            cur.push(ch);
        } else if is_ascii_word {
            if cur_is_cjk {
                flush(&mut cur, &mut out);
            }
            cur_is_cjk = false;
            cur.push(ch.to_ascii_lowercase());
        } else {
            flush(&mut cur, &mut out);
            cur_is_cjk = false;
        }
    }
    flush(&mut cur, &mut out);
    out
}

/// 切 n-gram（1..=2）。索引侧和查询侧**必须**调这一个函数。
fn grams(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    for run in runs(text) {
        let n = run.chars().count();
        if n == 0 {
            continue;
        }
        let chars: Vec<char> = run.chars().collect();
        for g in 1..=2.min(n) {
            for i in 0..=(n - g) {
                out.push(chars[i..i + g].iter().collect());
            }
        }
    }
    out
}

/// 去重但保序。查询词重复的 gram 只留一个，必免 BooleanQuery 里同一 term 多次。
fn uniq(mut v: Vec<String>) -> Vec<String> {
    let mut seen = std::collections::HashSet::new();
    v.retain(|x| seen.insert(x.clone()));
    v
}

// ============================================================================
// 索引 schema
// ============================================================================

/// Tantivy 侧字段。故意极少：只留「能判断相关度」的部分。
///
/// `key` 不是真的去搜，而是 fast field 用来回表：`(channel_idx << 32) | msg_id`。
/// 这样 Tantivy 命中后不用存原文，也能找回 SQLite 那一行。
#[derive(Clone, Copy)]
struct Fields {
    key: Field,
    body: Field,
    fname: Field,
}

struct Engine {
    index: Index,
    fields: Fields,
    db: Mutex<Connection>,
    /// 频道 id 列表，下标即 `channel_idx`。Tantivy 里只存小整数，省空间。
    channels: Vec<ChannelMeta>,
    searcher: RwLock<tantivy::Searcher>,
}

#[derive(Clone, Debug)]
struct ChannelMeta {
    cid: String,
    title: String,
    username: String,
    kind: String,
    participants: i64,
    n_msgs: i64,
}

/// 建索引用的 schema。
///
/// 注意 `body`/`fname` **没有** `.set_stored()`：存了会让索引膨胀约 5 倍，
/// 而结果展示需要的原文可以从 SQLite 取（那里本来就有一份）。
fn build_schema() -> (Schema, Fields) {
    let mut b = Schema::builder();

    // fast + stored 的 u64：既是回表键，也能做 range 查询
    let key = b.add_u64_field(
        "key",
        tantivy::schema::NumericOptions::default()
            .set_fast()
            .set_stored()
            .set_indexed(),
    );

    let ng = TextFieldIndexing::default()
        .set_tokenizer("ng")
        .set_index_option(IndexRecordOption::WithFreqsAndPositions);
    let ng_opts = TextOptions::default().set_indexing_options(ng);

    let body = b.add_text_field("body", ng_opts.clone());
    let fname = b.add_text_field("fname", ng_opts);

    (b.build(), Fields { key, body, fname })
}

/// ngram 分析器必须注册到索引实例上，且 `reuse=true` 打开的索引要重新注册。
fn register_tokenizer(index: &Index) {
    let manager: &TokenizerManager = index.tokenizers();
    let ngram = NgramTokenizer::new(1, 2, false).expect("ngram(1,2)");
    let analyzer = TextAnalyzer::builder(ngram).filter(LowerCaser).build();
    manager.register("ng", analyzer);
}

// ============================================================================
// 建索引
// ============================================================================

#[derive(Debug, Deserialize)]
struct IndexArgs {
    db: Option<PathBuf>,
    out: Option<PathBuf>,
    #[serde(default)]
    rebuild: bool,
}

fn open_db(path: &Path) -> anyhow::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .with_context(|| format!("打开 SQLite 失败: {}", path.display()))?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    Ok(conn)
}

fn load_channels(conn: &Connection) -> anyhow::Result<Vec<ChannelMeta>> {
    let mut st = conn.prepare(
        "SELECT cid, title, username, kind, participants, n_msgs \
         FROM channels ORDER BY cid",
    )?;
    let rows = st.query_map([], |r| {
        Ok(ChannelMeta {
            cid: r.get(0)?,
            title: r.get(1)?,
            username: r.get(2)?,
            kind: r.get(3)?,
            participants: r.get::<_, Option<i64>>(4)?.unwrap_or(0),
            n_msgs: r.get::<_, i64>(5).unwrap_or(0),
        })
    })?;
    let mut out = Vec::new();
    for r in rows {
        out.push(r?);
    }
    Ok(out)
}

struct Progress {
    docs: AtomicU64,
    started: std::time::Instant,
}

fn build_index(db: &Path, out: &Path, rebuild: bool) -> anyhow::Result<()> {
    let conn = open_db(db)?;
    let channels = load_channels(&conn)?;
    let channels: Vec<ChannelMeta> = channels
        .into_iter()
        .filter(|c| c.n_msgs > 0)
        .collect();
    anyhow::ensure!(!channels.is_empty(), "channels 表为空，先跑 collect.py");

    let by_cid: HashMap<&str, u32> = channels
        .iter()
        .enumerate()
        .map(|(i, c)| (c.cid.as_str(), i as u32))
        .collect();

    if rebuild && out.exists() {
        std::fs::remove_dir_all(out).ok();
    }
    std::fs::create_dir_all(out)?;

    let (schema, fields) = build_schema();
    let index = if out.join("meta.json").is_file() {
        // 已有索引：复用（--rebuild 时下面会 delete_all_documents）
        Index::open_in_dir(out)?
    } else {
        Index::create_in_dir(out, schema)?
    };
    register_tokenizer(&index);

    // 板子 8 核但只有 3.8 GiB 内存（含 tmpfs）。2 线程 × 128 MiB 稳。
    let mut writer: IndexWriter =
        index.writer_with_num_threads(2, 128 << 20)?;
    if rebuild {
        writer.delete_all_documents()?;
    }

    let prog = Progress {
        docs: AtomicU64::new(0),
        started: std::time::Instant::now(),
    };

    let mut st = conn.prepare(
        "SELECT channel, id, text, file_name, mime_class \
         FROM messages",
    )?;
    let mut rows = st.query([])?;

    let mut last_report = std::time::Instant::now();
    while let Some(row) = rows.next()? {
        let cid: String = row.get(0)?;
        let mid: i64 = row.get(1)?;
        let text: String = row.get(2)?;
        let fname: String = row.get(3)?;
        // mime_class 参与了分类，但索引只看文本；留着方便以后加筛选字段
        let _mcls: String = row.get(4)?;

        let Some(&ci) = by_cid.get(cid.as_str()) else {
            continue;
        };
        if mid < 0 {
            continue;
        }
        let key = ((ci as u64) << 32) | (mid as u32 as u64);

        writer.add_document(doc!(
            fields.key => key,
            fields.body => text,
            fields.fname => fname,
        ))?;

        let n = prog.docs.fetch_add(1, Ordering::Relaxed) + 1;
        if last_report.elapsed().as_secs() >= 5 {
            let secs = prog.started.elapsed().as_secs_f64().max(0.001);
            eprintln!(
                "  已索引 {n:>9} 条  {:.0}/s  {:.0}s",
                n as f64 / secs,
                secs
            );
            last_report = std::time::Instant::now();
        }
    }

    writer.commit()?;
    writer.wait_merging_threads()?;

    // **关键**：把 channel 顺序固化到索引目录里。
    // 索引内只存 channel_idx（省空间），如果 serve 时按当前 DB 重新排序，
    // 采集中途新增频道会让所有下标漂移，回表就取到别人的消息
    // （实测表现：搜「露出」返回一条完全不含「露」的文档）。
    let sidecar: Vec<serde_json::Value> = channels
        .iter()
        .map(|c| {
            serde_json::json!({
                "cid": c.cid, "title": c.title, "username": c.username,
                "kind": c.kind, "participants": c.participants, "n_msgs": c.n_msgs,
            })
        })
        .collect();
    std::fs::write(
        out.join("channels.json"),
        serde_json::to_vec_pretty(&sidecar)?,
    )?;

    let n = prog.docs.load(Ordering::Relaxed);
    let size: u64 = walk_dir(out).unwrap_or(0);
    println!(
        "索引完成：{} 频道 / {} 条 / {:.1} MiB / {:.0}s",
        channels.len(),
        n,
        size as f64 / 1048576.0,
        prog.started.elapsed().as_secs_f64()
    );
    Ok(())
}

fn walk_dir(p: &Path) -> anyhow::Result<u64> {
    let mut total = 0u64;
    for e in std::fs::read_dir(p)? {
        let e = e?;
        let md = e.metadata()?;
        if md.is_dir() {
            total += walk_dir(&e.path()).unwrap_or(0);
        } else {
            total += md.len();
        }
    }
    Ok(total)
}

// ============================================================================
// 查询
// ============================================================================

#[derive(Debug, Serialize)]
struct Hit {
    channel: String,
    channel_title: String,
    channel_username: String,
    msg_id: i64,
    title: String,
    body: String,
    fname: String,
    size: Option<i64>,
    size_h: String,
    mime: String,
    mime_class: String,
    category: String,
    date: Option<i64>,
    duration: Option<i64>,
    width: Option<i64>,
    height: Option<i64>,
    tags: Vec<String>,
    score: f64,
    link: String,
    link_app: String,
    thumb: Option<String>,
}

#[derive(Debug, Serialize)]
struct SearchResp {
    query: String,
    page: u32,
    total: usize,
    recall: usize,
    ms: f64,
    terms: Vec<String>,
    hits: Vec<Hit>,
}

#[derive(Debug, Deserialize)]
struct SearchQ {
    q: String,
    #[serde(default)]
    page: u32,
    /// 分类筛选：game / software / video / image / ebook / music / news / chat
    #[serde(default)]
    cat: String,
    /// 只要文件（排除纯文本）
    #[serde(default)]
    file: bool,
    /// 最小体积（字节）
    #[serde(default)]
    min_size: i64,
}

const PAGE: usize = 20;
const RECALL: usize = 200;

fn search_body(
    engine: &Engine,
    q: &str,
    page: u32,
    cat: &str,
    only_file: bool,
    min_size: i64,
) -> anyhow::Result<SearchResp> {
    let t0 = std::time::Instant::now();
    let terms = uniq(grams(q));
    if terms.is_empty() {
        return Ok(SearchResp {
            query: q.to_string(),
            page,
            total: 0,
            recall: 0,
            ms: 0.0,
            terms: vec![],
            hits: vec![],
        });
    }

    let searcher = engine.searcher.blocking_read();
    // 每个 gram 必须 ALL 命中（AND）—— 这是「不漏也不炸」的关键：
    // OR 会让「游戏」召回所有含「游」或「戏」的，噪声爆炸。
    let body_q = BooleanQuery::new(
        terms
            .iter()
            .map(|t| {
                (
                    Occur::Must,
                    Box::new(TermQuery::new(
                        Term::from_field_text(engine.fields.body, t),
                        IndexRecordOption::WithFreqs,
                    )) as Box<dyn tantivy::query::Query>,
                )
            })
            .collect(),
    );
    let name_q = BooleanQuery::new(
        terms
            .iter()
            .map(|t| {
                (
                    Occur::Must,
                    Box::new(TermQuery::new(
                        Term::from_field_text(engine.fields.fname, t),
                        IndexRecordOption::WithFreqs,
                    )) as Box<dyn tantivy::query::Query>,
                )
            })
            .collect(),
    );
    let any = BooleanQuery::new(vec![
        (Occur::Should, Box::new(body_q) as Box<dyn tantivy::query::Query>),
        (Occur::Should, Box::new(name_q) as Box<dyn tantivy::query::Query>),
    ]);

    let top = searcher.search(&any, &TopDocs::with_limit(RECALL))?;
    let recall = top.len();
    if top.is_empty() {
        return Ok(SearchResp {
            query: q.to_string(),
            page,
            total: 0,
            recall: 0,
            ms: (t0.elapsed().as_secs_f64() * 1000.0),
            terms,
            hits: vec![],
        });
    }

    // ---- 回表：一次 SQL 批量取全部召回行的元数据，避免 N+1 ----
    let mut keys: Vec<(u32, i64, f64)> = Vec::with_capacity(top.len());
    for (score, addr) in &top {
        let d = searcher.doc::<tantivy::TantivyDocument>(*addr)?;
        let key = d
            .get_first(engine.fields.key)
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let ci = (key >> 32) as u32;
        let mid = (key & 0xFFFF_FFFF) as i64;
        keys.push((ci, mid, *score as f64));
    }

    let conn = engine.db.lock().unwrap();
    let mut meta_map: HashMap<(u32, i64), MsgMeta> = HashMap::with_capacity(keys.len());
    let mut st = conn.prepare_cached(
        "SELECT date_ts, text, file_name, size, mime, mime_class, category, \
                duration, width, height, views, forwards, reactions, txt_len \
         FROM messages WHERE channel=? AND id=?",
    )?;
    for (ci, mid, _) in &keys {
        let cid = &engine.channels[*ci as usize].cid;
        if let Ok(m) = st.query_row(params![cid, mid], row_to_meta) {
            meta_map.insert((*ci, *mid), m);
        }
    }

    // ---- 精排：7 个信号 ----
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);

    let mut scored: Vec<(f64, u32, i64, f64)> = Vec::with_capacity(keys.len());
    for (ci, mid, bm25) in &keys {
        let Some(m) = meta_map.get(&(*ci, *mid)) else {
            continue;
        };
        // 分类过滤在精排前做：不符合的直接不进候选，省后面的计算
        if !cat.is_empty() && m.category != cat {
            continue;
        }
        if only_file && m.size.unwrap_or(0) <= 0 {
            continue;
        }
        if min_size > 0 && m.size.unwrap_or(0) < min_size {
            continue;
        }
        let s = rerank(bm25, m, q, &engine.channels[*ci as usize], now);
        scored.push((s, *ci, *mid, *bm25));
    }

    scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));

    // 尾部截断：低于最高分 15% 的丢掉，避免 ngram 的碎命中占满页面
    let cut = scored
        .first()
        .map(|(s, ..)| s * 0.15)
        .unwrap_or(0.0)
        .max(1.0);
    scored.retain(|(s, ..)| *s >= cut);

    let total = scored.len();
    let start = (page as usize) * PAGE;
    let page_rows: Vec<_> = scored.iter().skip(start).take(PAGE).collect();

    let mut hits = Vec::with_capacity(page_rows.len());
    for (s, ci, mid, _) in page_rows {
        let Some(m) = meta_map.get(&(*ci, *mid)) else {
            continue;
        };
        let ch = &engine.channels[*ci as usize];
        let tags = load_tags(&conn, &ch.cid, *mid).unwrap_or_default();
        let digits = ch.cid.trim_start_matches("-100");
        hits.push(Hit {
            channel: ch.cid.clone(),
            channel_title: ch.title.clone(),
            channel_username: ch.username.clone(),
            msg_id: *mid,
            title: if !m.file_name.is_empty() {
                m.file_name.clone()
            } else {
                m.text.chars().take(60).collect()
            },
            body: m.text.chars().take(500).collect(),
            fname: m.file_name.clone(),
            size: m.size,
            size_h: human_size(m.size),
            mime: m.mime.clone(),
            mime_class: m.mime_class.clone(),
            category: m.category.clone(),
            date: m.date_ts,
            duration: m.duration,
            width: m.width,
            height: m.height,
            tags,
            score: (s * 100.0).round() / 100.0,
            link: if ch.username.is_empty() {
                format!("https://t.me/c/{}/{}", digits, mid)
            } else {
                format!("https://t.me/{}/{}", ch.username, mid)
            },
            link_app: format!("tg://privatepost?channel={}&post={}", digits, mid),
            // 只有缩略图**真的存在**才给 URL。
            // 否则前端每张卡片都会先发一个必然 404 的请求，再走 onError 兜底
            // ——20 条结果就是 20 个多余请求，手机上体感明显。
            thumb: {
                let want = m.mime_class == "image" || m.mime_class == "video";
                let p = engine.cache_dir().join(format!("{}_{}.jpg", ch.cid, mid));
                if want && p.is_file() {
                    Some(format!("/img/{}/{}", ch.cid, mid))
                } else {
                    None
                }
            },
        });
    }

    Ok(SearchResp {
        query: q.to_string(),
        page,
        total,
        recall,
        ms: (t0.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0,
        terms,
        hits,
    })
}

#[derive(Debug)]
struct MsgMeta {
    date_ts: Option<i64>,
    text: String,
    file_name: String,
    size: Option<i64>,
    mime: String,
    mime_class: String,
    category: String,
    duration: Option<i64>,
    width: Option<i64>,
    height: Option<i64>,
    views: Option<i64>,
    forwards: Option<i64>,
    reactions: Option<i64>,
    txt_len: i64,
}

fn row_to_meta(r: &Row) -> rusqlite::Result<MsgMeta> {
    Ok(MsgMeta {
        date_ts: r.get(0)?,
        text: r.get(1)?,
        file_name: r.get(2)?,
        size: r.get(3)?,
        mime: r.get(4)?,
        mime_class: r.get(5)?,
        category: r.get(6)?,
        duration: r.get(7)?,
        width: r.get(8)?,
        height: r.get(9)?,
        views: r.get(10)?,
        forwards: r.get(11)?,
        reactions: r.get(12)?,
        txt_len: r.get(13).unwrap_or(0),
    })
}

fn load_tags(conn: &Connection, cid: &str, mid: i64) -> rusqlite::Result<Vec<String>> {
    let mut st = conn.prepare_cached("SELECT tag FROM tags WHERE channel=? AND id=?")?;
    let rows = st.query_map(params![cid, mid], |r| r.get(0))?;
    Ok(rows.filter_map(|x| x.ok()).collect())
}

fn human_size(n: Option<i64>) -> String {
    let Some(n) = n else { return String::new() };
    if n <= 0 {
        return String::new();
    }
    const U: [&str; 5] = ["B", "KiB", "MiB", "GiB", "TiB"];
    let mut v = n as f64;
    let mut i = 0;
    while v >= 1024.0 && i < U.len() - 1 {
        v /= 1024.0;
        i += 1;
    }
    if i == 0 {
        format!("{v:.0} {}", U[i])
    } else {
        format!("{v:.1} {}", U[i])
    }
}

/// 7 信号线性融合。每个权重都有实测理由，不是拍脑袋。
fn rerank(bm25: &f64, m: &MsgMeta, q: &str, ch: &ChannelMeta, now: i64) -> f64 {
    let mut s = *bm25;

    // 1. 正文精确子串（权重 4.0）
    //    ngram 必然让「1.2.3」召回「1.34.12.2」（共享数字/点片段）。
    //    不能改召回（会丢召回），只能靠原文完整匹配把它压回去。
    let qn: String = q.chars().filter(|c| !c.is_whitespace()).collect();
    let ql = qn.to_lowercase();
    if !ql.is_empty() {
        let fname_l = m.file_name.to_lowercase().replace(' ', "");
        let body_l = m.text.to_lowercase().replace(' ', "");
        if fname_l.contains(&ql) {
            s += 4.0;
        } else if body_l.contains(&ql) {
            s += 4.0 * 0.7;
        }
    }

    // 2. 频道权威度（权重 0.35）
    //    用 log1p 相对刻度而不是 min-max：实测频道质量差 1800 倍
    //    （平均转发 56 次 vs 0.03 次），min-max 会把小频道压成 0 分，
    //    等于「小频道永远不出结果」，那是 bug 不是排序。
    let p = ch.participants.max(0) as f64;
    let rank = if p > 0.0 {
        0.2 + 0.8 * ((1.0 + p).ln() / (1.0 + 500_000.0f64).ln()).min(1.0)
    } else {
        0.2
    };
    s += rank * 0.35;

    // 3. 新鲜度（权重 0.6，半衰期 365 天）
    //    资源类查询对时间不敏感，所以权重压低、半衰期放长。
    if let Some(ts) = m.date_ts {
        let age_days = ((now - ts).max(0) as f64) / 86400.0;
        s += 0.5f64.powf(age_days / 365.0) * 0.6;
    }

    // 4. 热度（权重 0.2）：log 压缩防单条爆款压制全部
    let pop = ((1 + m.views.unwrap_or(0)) as f64).log2()
        + ((1 + m.forwards.unwrap_or(0)) as f64).log2() * 1.5
        + ((1 + m.reactions.unwrap_or(0)) as f64).log2() * 1.2;
    s += (pop / 30.0).min(1.0) * 0.2;

    // 5. 文件质量（权重 0.3）：可安装/可解压 > 未知类型；太小多半是坏文件
    let mut qual = 0.0f64;
    if matches!(m.mime_class.as_str(), "apk" | "archive" | "binary") {
        qual += 0.3;
    }
    if m.size.unwrap_or(0) > 1 << 20 {
        qual += 0.2;
    }
    if !m.mime.is_empty() && !m.mime.contains("octet-stream") {
        qual += 0.2;
    }
    if m.size.unwrap_or(i64::MAX) < 4096 {
        qual -= 0.5;
    }
    let low = m.file_name.to_lowercase();
    if ["测试", "testing", "未完成", "sample", "demo"]
        .iter()
        .any(|x| low.contains(x))
    {
        qual -= 0.3;
    }
    s += qual.clamp(-0.5, 1.0) * 0.3;

    // 6. 极短文本惩罚（权重 0.8）：纯「x.apk」占位没有检索价值
    if m.txt_len < 8 && m.file_name.is_empty() {
        s -= 0.8;
    }

    // 7. 文件名命中加成（权重 0.8）：文件名词表小、区分度高
    if !ql.is_empty() && m.file_name.to_lowercase().contains(&ql) {
        s += 0.8;
    }

    s.max(0.0)
}

// ============================================================================
// HTTP
// ============================================================================

#[derive(Serialize)]
struct Stats {
    messages: i64,
    channels: usize,
    tags: i64,
    index_bytes: u64,
    classes: Vec<(String, i64)>,
    categories: Vec<(String, i64)>,
}

async fn handle_search(
    State(e): State<Arc<Engine>>,
    Query(q): Query<SearchQ>,
) -> Response {
    let qtext = q.q.trim().to_string();
    if qtext.is_empty() {
        return Json(SearchResp {
            query: String::new(),
            page: 0,
            total: 0,
            recall: 0,
            ms: 0.0,
            terms: vec![],
            hits: vec![],
        })
        .into_response();
    }
    if qtext.chars().count() > 64 {
        return (StatusCode::BAD_REQUEST, "关键词过长（≤64 字）").into_response();
    }
    let e2 = e.clone();
    let res = tokio::task::spawn_blocking(move || {
        search_body(&e2, &qtext, q.page, &q.cat, q.file, q.min_size)
    })
    .await;

    match res {
        Ok(Ok(r)) => Json(r).into_response(),
        Ok(Err(err)) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

async fn handle_stats(State(e): State<Arc<Engine>>) -> Response {
    let e2 = e.clone();
    let r = tokio::task::spawn_blocking(move || -> anyhow::Result<Stats> {
        let conn = e2.db.lock().unwrap();
        let messages: i64 = conn.query_row("SELECT count(*) FROM messages", [], |r| r.get(0))?;
        let tags: i64 = conn.query_row("SELECT count(*) FROM tags", [], |r| r.get(0))?;
        let mut st = conn.prepare(
            "SELECT mime_class, count(*) FROM messages GROUP BY mime_class ORDER BY 2 DESC",
        )?;
        let classes = st
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?
            .filter_map(|x| x.ok())
            .collect();
        let mut st = conn.prepare(
            "SELECT category, count(*) FROM messages GROUP BY category ORDER BY 2 DESC",
        )?;
        let categories = st
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?
            .filter_map(|x| x.ok())
            .collect();
        let index_bytes = walk_dir(&e2.index_path()).unwrap_or(0);
        Ok(Stats {
            messages,
            channels: e2.channels.len(),
            tags,
            index_bytes,
            classes,
            categories,
        })
    })
    .await;
    match r {
        Ok(Ok(s)) => Json(s).into_response(),
        Ok(Err(err)) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

async fn handle_channels(State(e): State<Arc<Engine>>) -> Response {
    #[derive(Serialize)]
    struct Ch<'a> {
        cid: &'a str,
        title: &'a str,
        username: &'a str,
        kind: &'a str,
        participants: i64,
        n_msgs: i64,
    }
    let v: Vec<Ch> = e
        .channels
        .iter()
        .map(|c| Ch {
            cid: &c.cid,
            title: &c.title,
            username: &c.username,
            kind: &c.kind,
            participants: c.participants,
            n_msgs: c.n_msgs,
        })
        .collect();
    Json(v).into_response()
}

async fn handle_health(State(e): State<Arc<Engine>>) -> Response {
    Json(serde_json::json!({
        "ok": true,
        "channels": e.channels.len(),
        "engine": "tantivy 0.22 (ngram 1-2, bm25 + 7-signal rerank)",
    }))
    .into_response()
}

async fn handle_index_html(State(e): State<Arc<Engine>>) -> Response {
    let p = e.web_dir().join("index.html");
    match std::fs::read_to_string(&p) {
        Ok(s) => Html(s).into_response(),
        Err(_) => (StatusCode::SERVICE_UNAVAILABLE, "UI 未构建：先跑 web/build.sh").into_response(),
    }
}

async fn handle_static(
    State(e): State<Arc<Engine>>,
    AxPath(path): AxPath<String>,
) -> Response {
    // 路径穿越防护：只允许 static/ 下的常规文件名
    if path.contains("..") || path.starts_with('/') {
        return StatusCode::NOT_FOUND.into_response();
    }
    let p = e.web_dir().join("static").join(&path);
    match std::fs::read(&p) {
        Ok(bytes) => {
            let ct = match p.extension().and_then(|x| x.to_str()) {
                Some("js") => "text/javascript; charset=utf-8",
                Some("css") => "text/css; charset=utf-8",
                Some("svg") => "image/svg+xml",
                Some("png") => "image/png",
                Some("woff2") => "font/woff2",
                _ => "application/octet-stream",
            };
            ([(header::CONTENT_TYPE, ct)], bytes).into_response()
        }
        Err(_) => StatusCode::NOT_FOUND.into_response(),
    }
}

async fn handle_image(
    State(e): State<Arc<Engine>>,
    AxPath((cid, mid)): AxPath<(String, i64)>,
) -> Response {
    let p = e.cache_dir().join(format!("{cid}_{mid}.jpg"));
    match std::fs::read(&p) {
        Ok(b) => (
            [(header::CONTENT_TYPE, "image/jpeg"),
             (header::CACHE_CONTROL, "public, max-age=86400")],
            b,
        )
            .into_response(),
        Err(_) => StatusCode::NOT_FOUND.into_response(),
    }
}

async fn handle_llms() -> Response {
    let text = "# tgsearch\n\n\
        本地 Telegram 频道资源搜索。Rust + tantivy，中文 1/2-gram 全文检索。\n\n\
        ## 接口\n\n\
        - `GET /api/search?q=关键词&page=0&cat=game&file=1&min_size=1048576`\n\
        - `GET /api/stats` 索引统计\n\
        - `GET /api/channels` 已索引频道清单\n\
        - `GET /api/health` 健康检查\n\
        - `GET /img/{channel}/{msg}` 缩略图\n\
        - `GET /openapi.json` OpenAPI 描述\n\n\
        ## 检索范围\n\n\
        账号已加入的全部频道（非人工挑选），每频道最新 3000 条。\n";
    ([(header::CONTENT_TYPE, "text/plain; charset=utf-8")], text).into_response()
}

/// 主题清单。前端用 CSS 变量切主题，这里给出可选值 + 推荐色，
/// Agent 与客户端都能据此渲染一致的外观。
async fn handle_themes() -> Response {
    Json(serde_json::json!({
        "default": "dark",
        "themes": [
            {"id": "dark",  "name": "深色", "bg": "#0b0b0d", "ink": "#f4f4f5", "accent": "#8b7bff"},
            {"id": "light", "name": "浅色", "bg": "#fafafa", "ink": "#18181b", "accent": "#6d5ef0"},
            {"id": "auto",  "name": "跟随系统", "bg": null, "ink": null, "accent": "#8b7bff"}
        ],
        "switch": "document.documentElement.dataset.theme"
    }))
    .into_response()
}

/// Agent 自描述。让 AI 不必读页面就知道这服务能干什么。
async fn handle_agent() -> Response {
    Json(serde_json::json!({
        "name": "tgsearch",
        "description": "本地 Telegram 频道资源搜索：中文 1/2-gram 全文检索 + 8 信号精排",
        "version": "2.0.0",
        "capabilities": {
            "search": {
                "endpoint": "/api/search",
                "params": {
                    "q": "关键词（中文单字/两字词/ASCII 片段/文件名）",
                    "page": "页码，从 0 开始",
                    "cat": "分类筛选：game/software/video/image/ebook/music/news/chat/adult/archive",
                    "file": "只要带文件的消息",
                    "min_size": "最小体积（字节）"
                }
            },
            "stats": {"endpoint": "/api/stats"},
            "channels": {"endpoint": "/api/channels"},
            "image": {"endpoint": "/img/{channel}/{msg}"}
        },
        "mcp": {"transport": "stdio", "invoke": "tgsearch mcp"},
        "cli": {"invoke": "tgsearch cli search --q 关键词"},
        "llms": "/llms.txt",
        "openapi": "/openapi.json"
    }))
    .into_response()
}

async fn handle_openapi() -> Response {
    Json(serde_json::json!({
        "openapi": "3.1.0",
        "info": {"title": "tgsearch", "version": "2.0.0"},
        "paths": {
            "/api/search": {"get": {"operationId": "search", "parameters": [
                {"name": "q", "in": "query", "required": true, "schema": {"type": "string"}},
                {"name": "page", "in": "query", "schema": {"type": "integer", "default": 0}},
                {"name": "cat", "in": "query", "schema": {"type": "string"}},
                {"name": "file", "in": "query", "schema": {"type": "boolean"}},
                {"name": "min_size", "in": "query", "schema": {"type": "integer"}}
            ]}},
            "/api/stats": {"get": {"operationId": "stats"}},
            "/api/channels": {"get": {"operationId": "channels"}},
            "/api/health": {"get": {"operationId": "health"}}
        }
    }))
    .into_response()
}

impl Engine {
    fn root(&self) -> PathBuf {
        // 数据目录约定：<db 所在目录>/…，web 与缓存由环境变量覆盖
        std::env::var("TGSEARCH_DATA")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("."))
    }
    fn index_path(&self) -> PathBuf {
        self.root().join("index")
    }
    fn web_dir(&self) -> PathBuf {
        std::env::var("TGSEARCH_WEB")
            .map(PathBuf::from)
            .unwrap_or_else(|_| self.root().join("web"))
    }
    fn cache_dir(&self) -> PathBuf {
        std::env::var("TGSEARCH_CACHE")
            .map(PathBuf::from)
            .unwrap_or_else(|_| self.root().join("thumbs"))
    }
}

// ============================================================================
// main
// ============================================================================

fn open_engine(db: &Path, index_dir: &Path) -> anyhow::Result<Engine> {
    anyhow::ensure!(db.is_file(), "找不到数据库：{}", db.display());
    anyhow::ensure!(index_dir.is_dir(), "找不到索引：{}", index_dir.display());

    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .with_context(|| format!("打开数据库失败: {}", db.display()))?;
    conn.pragma_update(None, "query_only", true).ok();

    // 频道表必须与建索引时**同序**，所以只认索引目录里的 sidecar。
    // 没有 sidecar 说明索引是旧版，直接拒绝启动，避免静默错配。
    let sidecar = index_dir.join("channels.json");
    let channels: Vec<ChannelMeta> = if sidecar.is_file() {
        let raw = std::fs::read(&sidecar)
            .with_context(|| format!("读 {}", sidecar.display()))?;
        let v: Vec<serde_json::Value> = serde_json::from_slice(&raw)?;
        v.iter()
            .map(|c| ChannelMeta {
                cid: c["cid"].as_str().unwrap_or("").to_string(),
                title: c["title"].as_str().unwrap_or("").to_string(),
                username: c["username"].as_str().unwrap_or("").to_string(),
                kind: c["kind"].as_str().unwrap_or("").to_string(),
                participants: c["participants"].as_i64().unwrap_or(0),
                n_msgs: c["n_msgs"].as_i64().unwrap_or(0),
            })
            .collect()
    } else {
        anyhow::bail!(
            "{} 缺少 channels.json：索引是旧版，请重新跑 `tgsearch index --rebuild`",
            index_dir.display()
        );
    };
    anyhow::ensure!(!channels.is_empty(), "channels.json 为空");

    let index = Index::open_in_dir(index_dir)
        .with_context(|| format!("打开索引失败: {}", index_dir.display()))?;
    register_tokenizer(&index);
    let schema = index.schema();
    let fields = Fields {
        key: schema.get_field("key")?,
        body: schema.get_field("body")?,
        fname: schema.get_field("fname")?,
    };
    let searcher = index.reader()?.searcher();

    Ok(Engine {
        index,
        fields,
        db: Mutex::new(conn),
        channels,
        searcher: RwLock::new(searcher),
    })
}

fn main() -> anyhow::Result<()> {
    let mut args = std::env::args().skip(1);
    let cmd = args.next().unwrap_or_else(|| "serve".to_string());

    match cmd.as_str() {
        "index" => {
            let db = std::env::var("TGSEARCH_DB")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("tgsearch.db"));
            let out = std::env::var("TGSEARCH_INDEX")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("index"));
            let rebuild = std::env::args().any(|a| a == "--rebuild");
            build_index(&db, &out, rebuild)
        }
        "serve" => {
            let db = std::env::var("TGSEARCH_DB")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("tgsearch.db"));
            let index_dir = std::env::var("TGSEARCH_INDEX")
                .map(PathBuf::from)
                .unwrap_or_else(|_| PathBuf::from("index"));
            let port: u16 = std::env::var("TGSEARCH_PORT")
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(8080);
            let host = std::env::var("TGSEARCH_HOST").unwrap_or_else(|_| "0.0.0.0".into());

            let engine = Arc::new(open_engine(&db, &index_dir)?);
            eprintln!(
                "tgsearch: {} 频道已装载，监听 http://{host}:{port}",
                engine.channels.len()
            );

            let rt = tokio::runtime::Builder::new_multi_thread()
                .worker_threads(2)
                .enable_all()
                .build()?;
            rt.block_on(async move {
                let app = Router::new()
                    .route("/api/search", get(handle_search))
                    .route("/api/stats", get(handle_stats))
                    .route("/api/channels", get(handle_channels))
                    .route("/api/health", get(handle_health))
                    .route("/llms.txt", get(handle_llms))
                    .route("/openapi.json", get(handle_openapi))
                    .route("/themes", get(handle_themes))
                    .route("/.well-known/agent.json", get(handle_agent))
                    .route("/static/*path", get(handle_static))
                    .route("/img/{cid}/{mid}", get(handle_image))
                    .route("/", get(handle_index_html))
                    .with_state(engine.clone());

                let listener = tokio::net::TcpListener::bind(format!("{host}:{port}")).await?;
                axum::serve(listener, app).await?;
                Ok::<_, anyhow::Error>(())
            })
        }
        "cli" => {
            let reg = cli::build_registry();
            // 把 "cli" 之后的参数交给 lilyco CLI 解析
            // clap 的 get_matches_from 期望第一个元素是程序名，
            // 少了它会把真正的子命令当成 argv[0] 吃掉（表现为 `search --help` 不认参数）。
            let mut argv: Vec<String> = vec!["tgsearch".to_string()];
            argv.extend(std::env::args().skip(2));
            lilyco::run_cli_registry_from("tgsearch", reg, argv);
            Ok(())
        }
        "mcp" => {
            let reg = cli::build_registry();
            lilyco::serve_mcp(reg);
            Ok(())
        }
        "--help" | "-h" | "help" => {
            println!(
                "tgsearch — Telegram 频道全量元数据搜索\n\n\
                 用法:\n  \
                 tgsearch index [--rebuild]   从 tgsearch.db 建 tantivy 索引\n  \
                 tgsearch serve               启动 HTTP 服务（Web + API）\n  \
                 tgsearch cli <cmd>           lilyco CLI：search / channels / stats\n  \
                 tgsearch mcp                 lilyco MCP stdio server\n\n\
                 环境变量:\n  \
                 TGSEARCH_DB        SQLite 路径（默认 tgsearch.db）\n  \
                 TGSEARCH_INDEX     索引目录（默认 index）\n  \
                 TGSEARCH_DATA      数据根（web/thumbs 默认在此下）\n  \
                 TGSEARCH_PORT      监听端口（默认 8080）\n"
            );
            Ok(())
        }
        other => Err(anyhow!("未知命令: {other}")),
    }
}
