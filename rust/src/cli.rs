//! lilyco 集成层：把 tgsearch 的检索能力暴露成 CLI + MCP + Web 三端。
//!
//! 为什么值得接这一层（而不是只写个 axum server）：
//!
//!   · **同一份能力真相**。命令行 `tgsearch-cli search -q 露出`、MCP 工具调用、
//!     Web 页面点搜索，三个入口共用同一个 `search_body()`，不会出现
//!     「网页能搜到、CLI 搜不到」这类分裂。
//!   · **AI 可直接调用**。`--mcp` 起 stdio MCP server，Agent 用 tool call
//!     就能检索，不需要理解 HTTP 或页面结构。
//!   · **schema 自动生成**。参数说明、类型、范围写在 struct 上，
//!     CLI 的 `--help`、MCP 的 `tools/list`、`--schema` 的 JSON 全部自动派生。
//!
//! 分层：本模块只做「参数 → 调用」的适配，检索逻辑仍在 `search_body()`。

use std::path::PathBuf;
use std::sync::Arc;

use lilyco::prelude::*;

use crate::{open_engine, search_body, Engine};

/// 搜索 tgsearch 索引
#[derive(App)]
#[app(run = "run_search")]
pub struct SearchCmd {
    /// 关键词：中文单字/两字词、ASCII 片段、文件名
    pub q: String,
    /// 页码，从 0 开始
    #[arg(default = 0, range = 0..=1000)]
    pub page: u32,
    /// 分类筛选：game / software / video / image / ebook / music / news / chat
    #[arg(default = "")]
    pub cat: String,
    /// 只看带文件的消息（排除纯文本）
    pub file: bool,
    /// 最小体积（字节），例如 1048576 = 1 MiB
    #[arg(default = 0)]
    pub min_size: i64,
    /// 结果条数上限
    #[arg(default = 20, range = 1..=200)]
    pub limit: usize,
}

fn run_search(a: &SearchCmd, _ctx: &Context) -> Result<serde_json::Value, AppError> {
    let db = std::env::var("TGSEARCH_DB")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("tgsearch.db"));
    let idx = std::env::var("TGSEARCH_INDEX")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("index"));
    let engine =
        open_engine(&db, &idx).map_err(|e| AppError::Runtime(format!("装载索引失败: {e}")))?;
    let mut r = search_body(&engine, &a.q, a.page, &a.cat, a.file, a.min_size, a.limit)
        .map_err(|e| AppError::Runtime(e.to_string()))?;
    r.hits.truncate(a.limit);
    serde_json::to_value(&r).map_err(|e| AppError::Runtime(e.to_string()))
}

/// 列出已索引的频道
#[derive(App)]
#[app(run = "run_channels")]
pub struct ChannelsCmd {
    /// 只列标题或用户名包含该串的频道
    #[arg(default = "")]
    pub search: String,
}

fn run_channels(a: &ChannelsCmd, _ctx: &Context) -> Result<serde_json::Value, AppError> {
    let db = std::env::var("TGSEARCH_DB")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("tgsearch.db"));
    let idx = std::env::var("TGSEARCH_INDEX")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("index"));
    let engine =
        open_engine(&db, &idx).map_err(|e| AppError::Runtime(format!("装载索引失败: {e}")))?;
    let needle = a.search.to_lowercase();
    let rows: Vec<serde_json::Value> = engine
        .channels
        .iter()
        .filter(|c| {
            needle.is_empty()
                || c.title.to_lowercase().contains(&needle)
                || c.username.to_lowercase().contains(&needle)
        })
        .map(|c| {
            serde_json::json!({
                "cid": c.cid,
                "title": c.title,
                "username": c.username,
                "kind": c.kind,
                "participants": c.participants,
                "n_msgs": c.n_msgs,
            })
        })
        .collect();
    Ok(serde_json::json!({
        "total": rows.len(),
        "channels": rows,
    }))
}

/// 索引统计
#[derive(App)]
#[app(run = "run_stats")]
pub struct StatsCmd {
    /// 是否按分类展开
    #[arg(default = "true")]
    pub verbose: bool,
}

fn run_stats(a: &StatsCmd, _ctx: &Context) -> Result<serde_json::Value, AppError> {
    let db = std::env::var("TGSEARCH_DB")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("tgsearch.db"));
    let idx = std::env::var("TGSEARCH_INDEX")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("index"));
    let engine =
        open_engine(&db, &idx).map_err(|e| AppError::Runtime(format!("装载索引失败: {e}")))?;
    let conn = engine.db.lock().unwrap();
    let messages: i64 = conn
        .query_row("SELECT count(*) FROM messages", [], |r| r.get(0))
        .unwrap_or(0);
    let tags: i64 = conn
        .query_row("SELECT count(*) FROM tags", [], |r| r.get(0))
        .unwrap_or(0);
    let mut out = serde_json::json!({
        "messages": messages,
        "channels": engine.channels.len(),
        "tags": tags,
    });
    if a.verbose {
        if let Ok(mut st) = conn
            .prepare("SELECT category, count(*) FROM messages GROUP BY category ORDER BY 2 DESC")
        {
            let cats: Vec<serde_json::Value> = st
                .query_map([], |r| {
                    Ok(serde_json::json!({
                        "category": r.get::<_, String>(0)?,
                        "n": r.get::<_, i64>(1)?,
                    }))
                })
                .map(|rows| rows.filter_map(|x| x.ok()).collect())
                .unwrap_or_default();
            out["categories"] = serde_json::json!(cats);
        }
    }
    Ok(out)
}

/// 构建 lilyco 注册表（CLI 与 MCP 共用）
pub fn build_registry() -> Registry {
    let mut reg = Registry::new();

    // derive 生成的 schema.name 是 struct 名（SearchCmd），CLI 里难看。
    // 这里统一改成短命令名，`tgsearch cli search -q 露出` 才好用。
    fn named<T: App>(name: &str) -> CommandSchema {
        let mut s = T::schema();
        s.name = name.to_string();
        s
    }
    for cmd in [
        RegisteredCommand::new("search", named::<SearchCmd>("search")).with_handler(Arc::new(
            |ctx: &Context, args: &serde_json::Value| {
                let map: std::collections::HashMap<String, serde_json::Value> = args
                    .as_object()
                    .cloned()
                    .unwrap_or_default()
                    .into_iter()
                    .collect();
                let a = SearchCmd::from_args(&map)?;
                run_search(&a, ctx)
            },
        )),
        RegisteredCommand::new("channels", named::<ChannelsCmd>("channels")).with_handler(
            Arc::new(|ctx: &Context, args: &serde_json::Value| {
                let map: std::collections::HashMap<String, serde_json::Value> = args
                    .as_object()
                    .cloned()
                    .unwrap_or_default()
                    .into_iter()
                    .collect();
                let a = ChannelsCmd::from_args(&map)?;
                run_channels(&a, ctx)
            }),
        ),
        RegisteredCommand::new("stats", named::<StatsCmd>("stats")).with_handler(Arc::new(
            |ctx: &Context, args: &serde_json::Value| {
                let map: std::collections::HashMap<String, serde_json::Value> = args
                    .as_object()
                    .cloned()
                    .unwrap_or_default()
                    .into_iter()
                    .collect();
                let a = StatsCmd::from_args(&map)?;
                run_stats(&a, ctx)
            },
        )),
    ] {
        let _ = reg.register(cmd);
    }
    reg
}

/// 给 `Engine` 用的辅助：确认 lilyco 注册表能装载
pub fn _assert_engine(_: &Engine) {}
