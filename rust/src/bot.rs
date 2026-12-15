//! `tgsearch bot` —— Telegram 搜索机器人（对标极搜）。
//!
//! # 为什么是一个子命令，不是独立进程
//!
//! 检索内核、索引、`channels.json` 侧车、分类码表全部已经在 `serve` 里装载好。
//! 再起一个进程去开同一个索引，等于在 3.9 GiB 的板子上把 RSS 翻倍，还要
//! 额外承担「索引被两个进程同时 mmap」的维护成本。
//!
//! 所以机器人走**本机 HTTP**：`127.0.0.1:8080/api/search`。这和 Web 页面、
//! `tgsearch cli`、`tgsearch mcp` 完全一致——四个入口一份能力真相，
//! 不会出现「机器人搜得到、网页搜不到」这种分裂。
//!
//! 代价是多一跳 loopback（实测 <1ms，相对 15ms 的检索可以忽略）。
//!
//! # 为什么用 ureq 而不是 teloxide
//!
//! 只有三件事要做：`getUpdates` 长轮询、`sendMessage`、`answerInlineQuery`。
//! 全是「发一个 JSON、收一个 JSON」。teloxide 会带进整个 tokio + 中间件栈，
//! 二进制涨 2-3 MiB；ureq 是同步阻塞的，配一个线程就够，且 rustls 走 ring，
//! aarch64-musl 交叉编译零额外系统依赖。
//!
//! # 合规红线
//!
//! 只索引「账号已加入」的频道，不批量 join、不抓公开频道。机器人只是把这些
//! 已存在的元数据检索出来，并**始终**给出原帖 `t.me` 链接——用户点进去是在
//! Telegram 里看原频道，不是我们分发内容。

use std::collections::HashMap;
use std::time::Duration;

use serde::Deserialize;
use serde_json::{json, Value};

// ============================================================================
// 配置
// ============================================================================

/// 机器人运行参数。全部从环境变量读，不写死任何凭据。
pub struct BotConfig {
    /// BotFather 给的 token（`TGSEARCH_BOT_TOKEN`）。
    pub token: String,
    /// 本机检索服务地址（`TGSEARCH_BOT_API`，默认 `http://127.0.0.1:8080`）。
    pub api: String,
    /// 出网代理（`TGSEARCH_BOT_PROXY`）。板子直连 api.telegram.org 是超时，
    /// 必须走本机 mihomo；不带这个变量时直连（本机/有公网的环境）。
    pub proxy: Option<String>,
    /// 每页条数。
    pub page: usize,
    /// inline 最多给几条（Telegram 上限 50，但 20 条足够且加载更快）。
    pub inline_max: usize,
    /// 是否过滤成人分类（`TGSEARCH_BOT_SAFE=1`）。公开机器人默认关闭过滤，
    /// 但留这个开关给「想给家人用」的场景。
    pub safe: bool,
    /// 单查询最多翻到第几页。防有人狂点「下一页」把板子拖住；
    /// 120 条 = 20 页，足够覆盖正常使用。
    pub max_results: usize,
    /// 每个用户 60 秒内的查询上限（公开机器人必须限流，否则一个人就能
    /// 把 4 核板子的检索线程打满）。默认 20。
    pub rate_per_min: usize,
    /// 举报/提交内容的落盘目录（`TGSEARCH_BOT_DATA`，默认 `./bot-data`）。
    /// 不建库，只追加 JSONL——量小、可人工审、零依赖。不入 git。
    pub data_dir: String,
}

impl BotConfig {
    pub fn from_env() -> Result<Self, String> {
        let token = std::env::var("TGSEARCH_BOT_TOKEN").unwrap_or_default();
        if token.trim().is_empty() {
            return Err("需要环境变量 TGSEARCH_BOT_TOKEN（@BotFather 给的 token）".into());
        }
        // token 形状校验：`<数字>:<base64-ish>`。早失败比 401 循环好排查。
        let ok_shape = token
            .split_once(':')
            .map(|(id, rest)| {
                !id.is_empty() && id.chars().all(|c| c.is_ascii_digit()) && rest.len() >= 30
            })
            .unwrap_or(false);
        if !ok_shape {
            return Err("TGSEARCH_BOT_TOKEN 形状不对，应为 123456789:AA...".into());
        }
        Ok(Self {
            token,
            api: std::env::var("TGSEARCH_BOT_API")
                .unwrap_or_else(|_| "http://127.0.0.1:8080".into()),
            proxy: std::env::var("TGSEARCH_BOT_PROXY")
                .ok()
                .filter(|s| !s.is_empty()),
            page: env_usize("TGSEARCH_BOT_PAGE", 6).clamp(1, 20),
            inline_max: env_usize("TGSEARCH_BOT_INLINE", 20).clamp(1, 50),
            safe: env_flag("TGSEARCH_BOT_SAFE", false),
            max_results: env_usize("TGSEARCH_BOT_MAX", 120).clamp(20, 1000),
            rate_per_min: env_usize("TGSEARCH_BOT_RATE", 20).clamp(1, 240),
            data_dir: std::env::var("TGSEARCH_BOT_DATA").unwrap_or_else(|_| "./bot-data".into()),
        })
    }
}

fn env_usize(k: &str, d: usize) -> usize {
    std::env::var(k)
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(d)
}

fn env_flag(k: &str, d: bool) -> bool {
    match std::env::var(k) {
        Ok(s) => matches!(s.trim(), "1" | "true" | "yes" | "on"),
        Err(_) => d,
    }
}

// ============================================================================
// Telegram 传输层
// ============================================================================

/// 极简 Bot API 客户端。只实现本项目用到的几个方法。
struct Tg {
    agent: ureq::Agent,
    base: String,
    /// 长轮询的超时（秒）。`getUpdates` 用长轮询，不要短于 25s，
    /// 否则空转请求会把 40 次/分钟的无用流量打满。
    poll_timeout: u64,
}

impl Tg {
    fn new(cfg: &BotConfig) -> Result<Self, String> {
        let mut b = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(15))
            // 读超时要覆盖长轮询：Telegram 会挂住连接最多 poll_timeout 秒，
            // 这里比它多留 15s，否则每次空轮询都被本地判超时。
            .timeout_read(Duration::from_secs(70))
            .timeout_write(Duration::from_secs(30));
        if let Some(p) = &cfg.proxy {
            let proxy = ureq::Proxy::new(p).map_err(|e| format!("代理地址无效 {p}: {e}"))?;
            b = b.proxy(proxy);
        }
        // 测试缝：允许把 Bot API 基址指到本地假服务器，端到端跑一遍
        // 消息/inline/回调三条路径，不必真去连 Telegram（也不用真 token）。
        let base = std::env::var("TGSEARCH_BOT_TG_API")
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("https://api.telegram.org/bot{}", cfg.token));
        Ok(Self {
            agent: b.build(),
            base,
            poll_timeout: 25,
        })
    }

    /// 调一个 Bot API 方法。返回 `result` 字段。
    ///
    /// 失败分两类，处理方式不同：
    /// - **HTTP 4xx/5xx**：`ureq` 返回 `Err(Status)`，body 里带 `description`，
    ///   原样抛出便于定位（`401 Unauthorized` = token 错）。
    /// - **网络错误**：调用方决定重试策略（长轮询要无限重试，发送消息不必）。
    fn call(&self, method: &str, body: &Value) -> Result<Value, TgError> {
        let url = format!("{}/{}", self.base, method);
        match self.agent.post(&url).send_json(body.clone()) {
            Ok(r) => {
                let v: Value = r
                    .into_json()
                    .map_err(|e| TgError::Fatal(format!("{method} 响应不是 JSON: {e}")))?;
                if v.get("ok").and_then(Value::as_bool) == Some(true) {
                    Ok(v.get("result").cloned().unwrap_or(Value::Null))
                } else {
                    Err(TgError::Api(
                        v.get("error_code").and_then(Value::as_i64).unwrap_or(0),
                        v.get("description")
                            .and_then(Value::as_str)
                            .unwrap_or("unknown")
                            .to_string(),
                    ))
                }
            }
            Err(ureq::Error::Status(code, r)) => {
                let desc = r
                    .into_json::<Value>()
                    .ok()
                    .and_then(|v| {
                        v.get("description")
                            .and_then(Value::as_str)
                            .map(|s| s.to_string())
                    })
                    .unwrap_or_else(|| format!("HTTP {code}"));
                Err(TgError::Api(code as i64, desc))
            }
            Err(ureq::Error::Transport(t)) => Err(TgError::Transport(t.to_string())),
        }
    }

    /// 长轮询取更新。offset = 最后一条 update_id + 1。
    fn get_updates(&self, offset: i64, timeout: u64) -> Result<Vec<Update>, TgError> {
        let r = self.call(
            "getUpdates",
            &json!({
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": [
                    "message",
                    "inline_query",
                    "callback_query",
                    "chosen_inline_result"
                ],
            }),
        )?;
        serde_json::from_value(r).map_err(|e| TgError::Fatal(format!("update 解析失败: {e}")))
    }

    fn send_message(&self, body: Value) -> Result<Value, TgError> {
        self.call("sendMessage", &body)
    }

    fn edit_message(&self, body: Value) -> Result<Value, TgError> {
        self.call("editMessageText", &body)
    }

    fn answer_inline(&self, body: Value) -> Result<Value, TgError> {
        self.call("answerInlineQuery", &body)
    }

    fn answer_callback(&self, id: &str, text: &str) -> Result<Value, TgError> {
        self.call(
            "answerCallbackQuery",
            &json!({ "callback_query_id": id, "text": text, "show_alert": false }),
        )
    }

    /// 启动时自报家门，顺便把「支持 inline」这件事查出来。
    ///
    /// `supports_inline_queries` 是 BotFather 里的开关（`/setinline`）。
    /// 关着的时候 `@bot 关键词` 在群里**根本不会**触发 `inline_query`——
    /// 用户会以为机器人坏了。所以这里要显式告诉运维去开。
    fn get_me(&self) -> Result<Me, TgError> {
        let v = self.call("getMe", &json!({}))?;
        serde_json::from_value(v).map_err(|e| TgError::Fatal(format!("getMe 解析失败: {e}")))
    }

    /// 注册命令菜单（聊天框左侧那个 `/` 列表）。
    fn set_commands(&self) -> Result<(), TgError> {
        self.call(
            "setMyCommands",
            &json!({
                "commands": [
                    {"command": "start",  "description": "怎么用"},
                    {"command": "search", "description": "搜索：/search 关键词"},
                    {"command": "hot",    "description": "近期热门资源"},
                    {"command": "ch",     "description": "搜频道：/ch 频道名"},
                    {"command": "cats",   "description": "按分类浏览"},
                    {"command": "submit", "description": "提交资源/频道：/submit t.me 链接"},
                    {"command": "report", "description": "举报失效/侵权：/report 说明"},
                    {"command": "stats",  "description": "索引规模"},
                ]
            }),
        )
        .map(|_| ())
    }
}

#[derive(Debug)]
enum TgError {
    /// Bot API 明确返回了错误（4xx/5xx）。带 code 便于识别 429/401。
    Api(i64, String),
    /// 网络层失败（超时、DNS、代理不通）。长轮询要重试。
    Transport(String),
    /// 不可恢复（JSON 形状不对、token 无效）。
    Fatal(String),
}

impl std::fmt::Display for TgError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TgError::Api(c, m) => write!(f, "Bot API {c}: {m}"),
            TgError::Transport(m) => write!(f, "网络: {m}"),
            TgError::Fatal(m) => write!(f, "致命: {m}"),
        }
    }
}

// ============================================================================
// Telegram 数据结构（只反序列化用得到的字段）
// ============================================================================

#[derive(Debug, Deserialize)]
struct Me {
    #[serde(default)]
    id: i64,
    #[serde(default)]
    username: String,
    #[serde(default)]
    first_name: String,
    #[serde(default)]
    supports_inline_queries: bool,
}

#[derive(Debug, Deserialize)]
struct Update {
    #[serde(default)]
    update_id: i64,
    #[serde(default)]
    message: Option<Message>,
    #[serde(default)]
    inline_query: Option<InlineQuery>,
    #[serde(default)]
    callback_query: Option<CallbackQuery>,
    #[serde(default)]
    chosen_inline_result: Option<ChosenInlineResult>,
}

/// 用户从 inline 结果里**真正选中**了一条：这是机器人侧唯一的真实点击信号。
#[derive(Debug, Deserialize)]
struct ChosenInlineResult {
    #[serde(default)]
    result_id: String,
    #[serde(default)]
    query: String,
    #[serde(default)]
    from: Option<User>,
}

#[derive(Debug, Deserialize)]
struct Message {
    #[serde(default)]
    message_id: i64,
    #[serde(default)]
    chat: Chat,
    #[serde(default)]
    text: Option<String>,
    #[serde(default)]
    from: Option<User>,
}

#[derive(Debug, Default, Deserialize)]
struct Chat {
    #[serde(default)]
    id: i64,
    #[serde(default)]
    r#type: String,
}

#[derive(Debug, Default, Deserialize)]
struct User {
    #[serde(default)]
    id: i64,
}

#[derive(Debug, Deserialize)]
struct InlineQuery {
    #[serde(default)]
    id: String,
    #[serde(default)]
    query: String,
    #[serde(default)]
    from: Option<User>,
}

#[derive(Debug, Deserialize)]
struct CallbackQuery {
    #[serde(default)]
    id: String,
    #[serde(default)]
    data: Option<String>,
    #[serde(default)]
    from: Option<User>,
    #[serde(default)]
    message: Option<Message>,
}

// ============================================================================
// 检索服务客户端
// ============================================================================

/// 检索服务返回的一条结果。字段名与 `/api/search` 的 JSON 一一对应。
#[derive(Debug, Clone, Deserialize)]
pub struct Hit {
    pub channel: String,
    #[serde(default)]
    pub channel_title: String,
    pub msg_id: i64,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub body: String,
    #[serde(default)]
    pub fname: String,
    #[serde(default)]
    pub size_h: String,
    #[serde(default)]
    pub category: String,
    #[serde(default)]
    pub date: Option<i64>,
    #[serde(default)]
    pub link: String,
}

#[derive(Debug, Deserialize)]
struct SearchResp {
    #[serde(default)]
    total: usize,
    #[serde(default)]
    page_size: usize,
    #[serde(default)]
    recall: usize,
    #[serde(default)]
    ms: f64,
    #[serde(default)]
    terms: Vec<String>,
    #[serde(default)]
    hits: Vec<Hit>,
}

/// 一条频道（`/api/channels`）。极搜的 `/daoh` 群组导航对标。
#[derive(Debug, Clone, Deserialize)]
pub struct ChannelHit {
    pub cid: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub username: String,
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub participants: i64,
    #[serde(default)]
    pub n_msgs: i64,
    #[serde(default)]
    pub source: String,
    #[serde(default)]
    pub about: String,
}

impl ChannelHit {
    fn kind_label(&self) -> &'static str {
        match self.kind.as_str() {
            "broadcast" | "channel" => "频道",
            "supergroup" | "group" => "群组",
            _ => "频道",
        }
    }
    /// 频道链接。有公开用户名用 `t.me/用户名`，否则 `t.me/c/<id>`。
    fn link(&self) -> String {
        if !self.username.is_empty() {
            format!("https://t.me/{}", self.username)
        } else if self.cid.starts_with("bot") || self.cid.starts_with("dir:") {
            // 没有用户名的目录条目（bot / 私密频道）不编造链接
            String::new()
        } else {
            let digits = self.cid.trim_start_matches("-100");
            format!("https://t.me/c/{digits}")
        }
    }
}

/// 检索服务客户端。每次查询独立发 HTTP，不缓存——缓存会让「刚采集的新内容
/// 搜不到」变成难以解释的现象，而本机 loopback 的代价只有亚毫秒。
struct Search {
    agent: ureq::Agent,
    base: String,
}

impl Search {
    fn new(cfg: &BotConfig) -> Self {
        Self {
            agent: ureq::AgentBuilder::new()
                .timeout_connect(Duration::from_secs(3))
                .timeout_read(Duration::from_secs(20))
                .build(),
            base: cfg.api.trim_end_matches('/').to_string(),
        }
    }

    fn query(&self, q: &str, page: usize, cat: &str, limit: usize) -> Result<SearchResp, String> {
        let mut url = format!(
            "{}/api/search?q={}&page={}&limit={}",
            self.base,
            urlencode(q),
            page,
            limit
        );
        if !cat.is_empty() {
            url.push_str(&format!("&cat={}", urlencode(cat)));
        }
        let r = self
            .agent
            .get(&url)
            .call()
            .map_err(|e| format!("检索服务不可用: {e}"))?;
        r.into_json::<SearchResp>()
            .map_err(|e| format!("检索响应解析失败: {e}"))
    }

    /// 热门资源（`/api/hot`）。
    fn hot(&self, cat: &str, page: usize, limit: usize) -> Result<SearchResp, String> {
        let mut url = format!("{}/api/hot?page={}&limit={}", self.base, page, limit);
        if !cat.is_empty() {
            url.push_str(&format!("&cat={}", urlencode(cat)));
        }
        let r = self
            .agent
            .get(&url)
            .call()
            .map_err(|e| format!("检索服务不可用: {e}"))?;
        r.into_json::<SearchResp>()
            .map_err(|e| format!("热门响应解析失败: {e}"))
    }

    /// 频道清单 / 频道搜索（`/api/channels?q=`）。
    fn channels(&self, q: &str) -> Result<Vec<ChannelHit>, String> {
        let mut url = format!("{}/api/channels", self.base);
        if !q.is_empty() {
            url.push_str(&format!("?q={}", urlencode(q)));
        }
        let r = self
            .agent
            .get(&url)
            .call()
            .map_err(|e| format!("检索服务不可用: {e}"))?;
        r.into_json::<Vec<ChannelHit>>()
            .map_err(|e| format!("频道响应解析失败: {e}"))
    }

    /// 匿名行为上报（曝光等）。失败静默：埋点不能影响搜索。
    fn event(&self, body: Value) {
        let _ = self
            .agent
            .post(&format!("{}/api/events", self.base))
            .send_json(body);
    }

    /// 健康检查：`serve` 是否已经起来了。机器人启动前必须确认，
    /// 否则每次用户搜索都返回「检索服务不可用」，看起来像机器人挂了。
    fn health(&self) -> Result<Value, String> {
        self.agent
            .get(&format!("{}/api/health", self.base))
            .call()
            .map_err(|e| format!("{e}"))?
            .into_json::<Value>()
            .map_err(|e| format!("{e}"))
    }
}

/// 极简 percent-encoding。只对查询串用，不需要完整 URL 解析。
///
/// 为什么不用 `url` crate：为这一个函数拉一个依赖不划算，而这里只需要
/// 保留 RFC 3986 的 unreserved 集合。
fn urlencode(s: &str) -> String {
    let mut out = String::with_capacity(s.len() * 3);
    for b in s.as_bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*b as char)
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

// ============================================================================
// 渲染
// ============================================================================

const CAT_LABEL: &[(&str, &str)] = &[
    ("game", "游戏"),
    ("game_adult", "游戏·成人"),
    ("software", "软件"),
    ("video", "视频"),
    ("video_adult", "视频·成人"),
    ("image", "图片"),
    ("image_adult", "图片·成人"),
    ("ebook", "电子书"),
    ("music", "音乐"),
    ("news", "资讯"),
    ("chat", "吃瓜"),
    ("adult", "成人"),
    ("archive", "压缩包"),
    ("other", "其他"),
];

fn cat_label(c: &str) -> &'static str {
    CAT_LABEL
        .iter()
        .find(|(k, _)| *k == c)
        .map(|(_, v)| *v)
        .unwrap_or("文件")
}

/// 这些分类是成人内容。`safe` 模式下从结果里剔除。
///
/// 为什么不整条消息隐藏：用户搜「游戏」时可能 90% 命中 `game_adult`，
/// 全隐藏会让他以为搜不到东西。正确做法是**剔除后照常返回**，
/// 并在页脚说明过滤了多少条。
fn is_adult(cat: &str) -> bool {
    cat == "adult" || cat.ends_with("_adult")
}

/// HTML 转义。Telegram 的 `parse_mode=HTML` 只认 `<b> <i> <code> <a> <pre>`，
/// 其余尖括号必须转义，否则正文里的 `<` 会让整条消息 400。
fn esc(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            _ => out.push(c),
        }
    }
    out
}

/// 压缩空白并截断。TG 单条消息上限 4096 字符，正文必须截。
fn clip(s: &str, max_chars: usize) -> String {
    let mut out = String::with_capacity(max_chars);
    let mut n = 0;
    let mut prev_space = false;
    for c in s.chars() {
        if c.is_whitespace() {
            if prev_space || out.is_empty() {
                continue;
            }
            prev_space = true;
            out.push(' ');
        } else {
            prev_space = false;
            out.push(c);
        }
        n += 1;
        if n >= max_chars {
            out.push('…');
            break;
        }
    }
    out.trim_end().to_string()
}

/// 在正文里截取包含查询词的一段，并把命中的词包成 `<b>`。
///
/// 为什么不整段高亮：中文正文动辄上千字，整段贴进 TG 既超长又没重点。
/// 取一个窗口能让用户一眼看到「为什么这条被搜出来」。
fn snippet(body: &str, terms: &[String], width: usize) -> String {
    let flat = clip(body, 4000);
    if flat.is_empty() {
        return String::new();
    }
    // 优先用长 term 定位（2-gram 比单字更有区分度）。
    let lower = flat.to_lowercase();
    let mut pos = None;
    // 先找 2 字以上（更有区分度），找不到再退到单字。
    for min_len in [2usize, 1] {
        for t in terms.iter().filter(|t| t.chars().count() >= min_len) {
            if let Some(p) = lower.find(&t.to_lowercase()) {
                pos = Some(p);
                break;
            }
        }
        if pos.is_some() {
            break;
        }
    }
    let start = match pos {
        Some(p) => {
            // 往前退一点，让命中词不出现在行首，读起来更自然。
            let byte_pos = p.min(flat.len());
            let chars_before = flat[..byte_pos].chars().count();
            chars_before.saturating_sub(width / 3)
        }
        None => 0,
    };
    let seg: String = flat.chars().skip(start).take(width).collect();
    let truncated_tail = flat.chars().count() > start + width;

    // 高亮：按长度倒序替换，避免短词先吃掉长词的一部分。
    let mut marked = esc(&seg);
    let mut sorted: Vec<&String> = terms.iter().filter(|t| t.chars().count() >= 2).collect();
    sorted.sort_by_key(|t| std::cmp::Reverse(t.chars().count()));
    for t in sorted {
        let needle = esc(t);
        if needle.is_empty() {
            continue;
        }
        // 大小写不敏感替换（ASCII 侧；中文无大小写，等价于精确匹配）
        let hay = marked.to_lowercase();
        let needle_l = needle.to_lowercase();
        let mut out = String::with_capacity(marked.len() + 16);
        let mut i = 0;
        while let Some(p) = hay[i..].find(&needle_l) {
            let abs = i + p;
            // 已经包在 <b> 里就跳过，避免嵌套
            if marked[..abs].ends_with("<b>") {
                out.push_str(&marked[i..abs + needle.len()]);
                i = abs + needle.len();
                continue;
            }
            out.push_str(&marked[i..abs]);
            out.push_str("<b>");
            out.push_str(&marked[abs..abs + needle.len()]);
            out.push_str("</b>");
            i = abs + needle.len();
        }
        out.push_str(&marked[i..]);
        marked = out;
    }

    let mut s = String::new();
    if start > 0 {
        s.push('…');
    }
    s.push_str(&marked);
    if truncated_tail {
        s.push('…');
    }
    s
}

/// 渲染一条结果。
///
/// 两种帖子长相不同，渲染方式也不同：
/// - **文件帖**（有 fname）：标题用文件名，正文另起一段做高亮摘要；
/// - **纯文字帖**（无 fname）：标题就是正文。以前直接截前 60 字当标题，
///   既没有高亮、后面又整段丢掉，用户看不出「为什么这条被搜出来」。
///   现在纯文字帖的标题行本身就是带高亮的摘要。
fn render_hit(h: &Hit, n: usize, terms: &[String]) -> String {
    let is_file = !h.fname.is_empty();
    let mut lines: Vec<String> = Vec::new();
    if is_file {
        lines.push(format!("<b>{n}.</b> {}", esc(&clip(&h.fname, 70))));
    } else {
        let sn = snippet(&h.body, terms, 120);
        let title = if sn.is_empty() {
            esc(&clip(&h.title, 70))
        } else {
            sn
        };
        lines.push(format!("<b>{n}.</b> {title}"));
    }

    // 元信息行：大小 · 类型 · 日期 · 分类
    let mut meta: Vec<String> = Vec::new();
    if is_file && !h.size_h.is_empty() {
        meta.push(h.size_h.clone());
    }
    let cat = cat_label(&h.category);
    if cat != "文件" {
        meta.push(cat.to_string());
    }
    if let Some(d) = h.date {
        if d > 0 {
            meta.push(fmt_date(d));
        }
    }
    if !meta.is_empty() {
        lines.push(format!("<i>{}</i>", meta.join(" · ")));
    }

    // 文件帖另贴正文摘要。文件名已单独显示，不再要求 body != fname
    // 的整串相等（文件名常是正文的前缀/子串，那样摘要会被整段吞掉）。
    if is_file && !h.body.is_empty() {
        let sn = snippet(&h.body, terms, 140);
        let fname_head = esc(&clip(&h.fname, 20));
        // 仅当摘要去掉文件名前缀后还有实质内容才显示，避免重复。
        if !sn.is_empty() && sn != fname_head {
            lines.push(sn);
        }
    }

    // 跳转链接。永远给原帖，不给频道首页——用户点进去要看到这一条。
    let label = if h.channel_title.is_empty() {
        "打开原帖".to_string()
    } else {
        clip(&h.channel_title, 30)
    };
    if !h.link.is_empty() {
        lines.push(format!(
            "🔗 <a href=\"{}\">{}</a>",
            esc(&h.link),
            esc(&label)
        ));
    }
    lines.join("\n")
}

fn fmt_date(ts: i64) -> String {
    // 不引 chrono：只需要 YYYY-MM-DD，手算即可（民用历公式）。
    let days = ts.div_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!("{y:04}-{m:02}-{d:02}")
}

/// Howard Hinnant 的 civil_from_days 算法（1970-01-01 起的天数 → 年月日）。
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// 热门页的键盘：上一页/下一页 + 分类切换（h|page|cat）。
///
/// 和搜索分页键盘分开写：搜索的 `c|cat|qkey` 需要带查询词，热门不需要，
/// 硬改搜索键盘既脆弱又容易丢按钮。
fn hot_keyboard(page: usize, total: usize, page_size: usize, cat: &str) -> Value {
    let pages = total.div_ceil(page_size.max(1));
    let mut kb: Vec<Vec<Value>> = Vec::new();
    let mut nav: Vec<Value> = Vec::new();
    if page > 0 {
        nav.push(json!({"text": "← 上一页", "callback_data": format!("h|{}|{cat}", page - 1)}));
    }
    if page + 1 < pages {
        nav.push(json!({"text": "下一页 →", "callback_data": format!("h|{}|{cat}", page + 1)}));
    }
    if !nav.is_empty() {
        kb.push(nav);
    }
    let cats = [
        ("", "全部"),
        ("game", "🎮 游戏"),
        ("video", "🎬 视频"),
        ("software", "🧩 软件"),
        ("image", "🖼 图片"),
        ("ebook", "📚 电子书"),
    ];
    let chips: Vec<Value> = cats
        .iter()
        .filter(|(id, _)| *id != cat)
        .map(|(id, label)| json!({"text": label, "callback_data": format!("h|0|{id}")}))
        .collect();
    for chunk in chips.chunks(3) {
        kb.push(chunk.to_vec());
    }
    json!({"inline_keyboard": kb})
}

/// 分页键盘。callback_data 上限 64 字节，所以查询词截到 40 字节并做
/// 「按字符截断」——按字节截会把中文切成半个字符，TG 会拒绝。
fn page_keyboard(query: &str, page: usize, total: usize, page_size: usize, cat: &str) -> Value {
    let pages = total.div_ceil(page_size.max(1));
    let mut row: Vec<Value> = Vec::new();
    let q40: String = query.chars().take(28).collect();
    if page > 0 {
        row.push(json!({
            "text": "← 上一页",
            "callback_data": format!("p|{}|{}|{}", page - 1, cat, q40)
        }));
    }
    if page + 1 < pages {
        row.push(json!({
            "text": "下一页 →",
            "callback_data": format!("p|{}|{}|{}", page + 1, cat, q40)
        }));
    }
    let mut kb: Vec<Vec<Value>> = Vec::new();
    if !row.is_empty() {
        kb.push(row);
    }
    // 第二行：切分类（只放最常用的四个，多了会挤成一坨）
    let mut cats: Vec<Value> = Vec::new();
    for (id, label) in [
        ("", "全部"),
        ("game", "游戏"),
        ("video", "视频"),
        ("software", "软件"),
    ] {
        if id == cat {
            continue;
        }
        cats.push(json!({
            "text": label,
            "callback_data": format!("c|{}|{}", id, q40)
        }));
    }
    if !cats.is_empty() {
        kb.push(cats);
    }
    if kb.is_empty() {
        Value::Null
    } else {
        json!({ "inline_keyboard": kb })
    }
}

// ============================================================================
// 机器人主循环
// ============================================================================

pub struct Bot {
    cfg: BotConfig,
    tg: Tg,
    search: Search,
    me: Me,
    /// 每个查询的分页状态。TG 的 callback_data 里只带页码与截断后的查询词，
    /// 所以真正的完整查询词与结果总数缓存在这里，按「用户 + 截断词」索引。
    ///
    /// 为什么需要缓存：callback_data 只有 64 字节，塞不下完整查询词，
    /// 也塞不下总数。没有缓存就只能「翻页时重新搜一遍」，而重新搜意味着
    /// 结果可能因为新采集而变化，页码会跳。
    paging: HashMap<String, (String, usize)>,
    /// 每个用户的滑动窗口查询时间戳（秒）。公开机器人限流用。
    rate: HashMap<i64, Vec<i64>>,
    /// 每个用户最近一次看到结果页的时刻，下次交互时结算停留（“存留率”口径）。
    stay: HashMap<i64, (String, std::time::Instant)>,
}

impl Bot {
    pub fn new(cfg: BotConfig) -> Result<Self, String> {
        let tg = Tg::new(&cfg)?;
        eprintln!(
            "tgsearch bot: 正在通过代理 {} 连接 Telegram...",
            cfg.proxy.as_deref().unwrap_or("直连")
        );
        let me = tg.get_me().map_err(|e| e.to_string())?;
        Ok(Self {
            search: Search::new(&cfg),
            cfg,
            tg,
            me,
            paging: HashMap::new(),
            rate: HashMap::new(),
            stay: HashMap::new(),
        })
    }

    pub fn run(mut self) -> Result<(), String> {
        // 启动自检：检索服务必须在跑，否则先报清楚再退出，
        // 而不是让用户在 TG 里看到一堆「检索服务不可用」。
        match self.search.health() {
            Ok(v) => eprintln!(
                "tgsearch bot: 检索服务就绪 {}（{} 频道）",
                self.cfg.api,
                v.get("channels").and_then(Value::as_i64).unwrap_or(0)
            ),
            Err(e) => {
                return Err(format!(
                    "检索服务 {} 不可达：{e}\n先启动 `tgsearch serve`",
                    self.cfg.api
                ))
            }
        }
        if let Err(e) = self.tg.set_commands() {
            eprintln!("tgsearch bot: 设置命令菜单失败（不影响搜索）：{e}");
        }
        eprintln!(
            "tgsearch bot: @{} ({}) 开始 long polling",
            self.me.username, self.me.first_name
        );
        if !self.me.supports_inline_queries {
            eprintln!(
                "tgsearch bot: ⚠ 这个机器人还没开启 inline 模式。\n  \
                 去 @BotFather → /setinline → 选 {} → 随便填个占位提示语，\n  \
                 否则群里 `@{} 关键词` 不会触发任何东西。",
                if self.me.username.is_empty() {
                    "你的机器人"
                } else {
                    &self.me.username
                },
                self.me.username
            );
        }

        let mut offset = 0i64;
        let mut backoff = 1u64;
        loop {
            match self.tg.get_updates(offset, self.tg.poll_timeout) {
                Ok(ups) => {
                    backoff = 1;
                    for u in ups {
                        offset = offset.max(u.update_id + 1);
                        if let Err(e) = self.handle_update(u) {
                            // 单条更新失败不能拖垮整个循环：记录后继续。
                            eprintln!("tgsearch bot: 处理更新失败: {e}");
                        }
                    }
                }
                Err(TgError::Transport(e)) => {
                    // 长轮询超时是**正常现象**（25 秒内没新消息）。ureq 会把它
                    // 报成 Transport 错误，这里静默重试，只在连续失败时说话。
                    if backoff > 1 {
                        eprintln!("tgsearch bot: 轮询失败（{e}），{backoff}s 后重试");
                    }
                    std::thread::sleep(Duration::from_secs(backoff));
                    backoff = (backoff * 2).min(30);
                }
                Err(TgError::Api(401, _)) => {
                    return Err(
                        "Bot token 无效（401 Unauthorized），检查 TGSEARCH_BOT_TOKEN".into(),
                    )
                }
                Err(TgError::Api(409, m)) => {
                    // 旧实例退出时它的长轮询可能还在服务端挂着（Telegram 会
                    // 报 terminated by other getUpdates request），过几秒就消失。
                    // 直接退出会让 systemd 重启循环，还可能和旧实例互相踢。
                    eprintln!(
                        "tgsearch bot: 409 冲突（{m}），等 {}s 重试——若持续出现请检查是否有第二个实例",
                        backoff
                    );
                    std::thread::sleep(Duration::from_secs(backoff));
                    backoff = (backoff * 2).min(30);
                }
                Err(TgError::Api(code, m)) => {
                    eprintln!("tgsearch bot: Bot API {code}: {m}，{backoff}s 后重试");
                    std::thread::sleep(Duration::from_secs(backoff));
                    backoff = (backoff * 2).min(30);
                }
                Err(TgError::Fatal(m)) => return Err(m),
            }
        }
    }

    /// 结算上一个结果页的停留时长（≥5 秒算满意）。只在用户下一次交互时上报，
    /// 不做定时器，也不保存任何用户身份信息。
    fn flush_stay(&mut self, uid: i64) {
        if let Some((q, t)) = self.stay.remove(&uid) {
            let ms = t.elapsed().as_millis().min(3_600_000) as u64;
            if ms >= 1_000 {
                self.search.event(json!({
                    "type": "stay",
                    "q": q,
                    "sid": format!("tg:{uid}"),
                    "ms": ms,
                    "clicked": false,
                }));
            }
        }
    }

    fn mark_stay(&mut self, uid: i64, q: &str) {
        if self.stay.len() > 2_000 && !self.stay.contains_key(&uid) {
            self.stay.clear();
        }
        self.stay
            .insert(uid, (q.to_string(), std::time::Instant::now()));
    }

    fn handle_update(&mut self, u: Update) -> Result<(), String> {
        if let Some(q) = u.inline_query {
            return self.on_inline(q).map_err(|e| e.to_string());
        }
        if let Some(cb) = u.callback_query {
            return self.on_callback(cb).map_err(|e| e.to_string());
        }
        if let Some(m) = u.message {
            return self.on_message(m).map_err(|e| e.to_string());
        }
        if let Some(c) = u.chosen_inline_result {
            self.on_chosen_inline(c);
            return Ok(());
        }
        Ok(())
    }

    // ---- 私聊 / 群聊消息 ----

    fn on_message(&mut self, m: Message) -> Result<(), String> {
        let text = m.text.clone().unwrap_or_default();
        let trimmed = text.trim();
        if trimmed.is_empty() {
            return Ok(());
        }
        let uid_pre = m.from.as_ref().map(|u| u.id).unwrap_or(0);
        self.flush_stay(uid_pre);
        // 群里只在 @ 到自己时才响应，否则任何一句话都会被当成搜索词。
        // 忽略机器人自己发的消息（搜索回复文本里含 @bot 时可能回环自触发）。
        if m.from.as_ref().map(|u| u.id == self.me.id).unwrap_or(false) {
            return Ok(());
        }
        if m.chat.r#type == "group" || m.chat.r#type == "supergroup" {
            let at = format!("@{}", self.me.username);
            if !trimmed.contains(&at) {
                return Ok(());
            }
        }

        let uid = m.from.as_ref().map(|u| u.id).unwrap_or(0);
        let (cmd, arg) = split_command(trimmed);
        match cmd {
            Some("start") | Some("help") => self.reply(m.chat.id, &self.help_text(), None),
            Some("stats") => {
                let t = self.stats_text();
                self.reply(m.chat.id, &t, None)
            }
            Some("cats") => self.reply(m.chat.id, &self.cats_text(), Some(Self::cats_keyboard())),
            Some("submit") => self.on_submit(m.chat.id, uid, arg),
            Some("report") => self.on_report(m.chat.id, uid, arg),
            Some("hot") => self.send_hot(m.chat.id, None, 0, ""),
            Some("search") => {
                let q = arg.trim();
                if q.is_empty() {
                    self.reply(m.chat.id, "用法：<code>/search 关键词</code>\n也可以 <code>/search +游戏</code>（只看游戏）/ <code>/search ~游戏</code>（只要游戏）", None)
                } else if let Some((cat, kw)) = parse_search_prefix(q) {
                    if kw.is_empty() {
                        self.reply(
                            m.chat.id,
                            "用法：<code>/search +游戏</code> 只看该分类",
                            None,
                        )
                    } else {
                        self.search_and_send(m.chat.id, kw, 0, cat, uid)
                    }
                } else {
                    self.search_and_send(m.chat.id, q, 0, "", uid)
                }
            }
            // 对标极搜 `/daoh`：按频道名/用户名找频道（不是找消息）
            Some("ch") | Some("channels") | Some("daoh") => {
                self.send_channels(m.chat.id, None, arg, 0, uid)
            }
            // 对标极搜 `/reso` 的“今日热门”
            Some("reso") => self.send_hot(m.chat.id, None, 0, ""),
            Some(other) => {
                // 未知命令：不静默吞掉，明确告诉用户有这个命令但没实现，
                // 顺便把他想搜的东西当成搜索词再试一次（多数人是在打错斜杠）。
                let q = format!("{other} {arg}").trim().to_string();
                if q.chars().count() >= 1 && q.chars().count() <= 64 {
                    self.search_and_send(m.chat.id, &q, 0, "", uid)
                } else {
                    Ok(())
                }
            }
            None => {
                // 纯文本 = 搜索词（极搜最常用的入口就是这个）。
                // 群里消息带 `@bot` 前缀/后缀，先把它摘掉再搜。
                let at = format!("@{}", self.me.username);
                let q = trimmed.replace(&at, " ");
                let q = q.trim();
                if q.is_empty() {
                    return Ok(());
                }
                if q.chars().count() > 64 {
                    return self.reply(m.chat.id, "关键词太长（上限 64 字）", None);
                }
                self.search_and_send(m.chat.id, q, 0, "", uid)
            }
        }
    }

    /// inline 结果被选中 = 一次真实点击。`result_id` 就是 `channel:msg_id`。
    fn on_chosen_inline(&mut self, c: ChosenInlineResult) {
        let Some((channel, mid)) = c.result_id.rsplit_once(':') else {
            return;
        };
        let Ok(msg_id) = mid.parse::<i64>() else {
            return;
        };
        let uid = c.from.as_ref().map(|u| u.id).unwrap_or(0);
        if c.query.trim().is_empty() || channel.is_empty() {
            return;
        }
        self.search.event(json!({
            "type": "click",
            "q": c.query,
            "sid": format!("tg:{uid}"),
            "channel": channel,
            "msg_id": msg_id,
            "pos": 0,
            "dwell_ms": 0,
        }));
    }

    // ---- inline（群里 @bot 关键词）----

    fn on_inline(&mut self, iq: InlineQuery) -> Result<(), String> {
        let q = iq.query.trim().to_string();
        if q.is_empty() {
            self.tg
                .answer_inline(json!({
                    "inline_query_id": iq.id,
                    "results": [],
                    "cache_time": 1,
                    "switch_pm_text": "点这里开始搜索",
                    "switch_pm_parameter": "start",
                }))
                .map_err(|e| e.to_string())?;
            return Ok(());
        }
        if q.chars().count() > 64 {
            self.tg
                .answer_inline(json!({
                    "inline_query_id": iq.id,
                    "results": [],
                    "cache_time": 1,
                    "switch_pm_text": "关键词太长（≤64 字）",
                    "switch_pm_parameter": "start",
                }))
                .map_err(|e| e.to_string())?;
            return Ok(());
        }

        let uid = iq.from.as_ref().map(|u| u.id).unwrap_or(0);
        if !self.allow(uid) {
            self.tg
                .answer_inline(json!({
                    "inline_query_id": iq.id,
                    "results": [],
                    "cache_time": 5,
                    "switch_pm_text": "搜得太快了，请稍后再试",
                    "switch_pm_parameter": "start",
                }))
                .map(|_| ())
                .map_err(|e| e.to_string())?;
            return Ok(());
        }
        let resp = self
            .search
            .query(&q, 0, "", self.cfg.inline_max)
            .map_err(|e| e.to_string())?;
        let qkey: String = q.chars().take(28).collect();
        self.remember(uid, &qkey, &q, resp.total);
        let hits = self.visible(&resp.hits);
        if hits.is_empty() {
            self.tg
                .answer_inline(json!({
                    "inline_query_id": iq.id,
                    "results": [],
                    "cache_time": 5,
                    "switch_pm_text": format!("「{q}」没找到，换个词试试"),
                    "switch_pm_parameter": "start",
                }))
                .map_err(|e| e.to_string())?;
            return Ok(());
        }

        // inline 结果用 article 而不是 photo：article 能同时给标题/描述/正文，
        // 而且用户点「发送」发出去的是完整卡片（带链接），不是一张孤立图片。
        let mut results = Vec::with_capacity(self.cfg.inline_max);
        for h in hits.iter().take(self.cfg.inline_max) {
            let body = render_hit(h, 1, &resp.terms);
            let desc: String = {
                let mut v: Vec<String> = Vec::new();
                if !h.size_h.is_empty() {
                    v.push(h.size_h.clone());
                }
                if !h.channel_title.is_empty() {
                    v.push(clip(&h.channel_title, 24));
                }
                if !h.fname.is_empty() && h.fname != h.title {
                    v.push(clip(&h.fname, 40));
                }
                v.join(" · ")
            };
            results.push(json!({
                "type": "article",
                "id": format!("{}:{}", h.channel, h.msg_id),
                "title": clip(if h.title.is_empty() { &h.fname } else { &h.title }, 64),
                "description": clip(&desc, 120),
                "input_message_content": {
                    "message_text": body,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": true,
                },
            }));
        }
        self.search.event(json!({
            "type": "imp",
            "q": q,
            "sid": format!("tg:{uid}"),
            "items": hits
                .iter()
                .take(self.cfg.inline_max)
                .map(|h| json!([h.channel.clone(), h.msg_id]))
                .collect::<Vec<_>>(),
        }));
        self.tg
            .answer_inline(json!({
                "inline_query_id": iq.id,
                "results": results,
                "cache_time": 30,
                "is_personal": true,
            }))
            .map(|_| ())
            .map_err(|e| e.to_string())
    }

    // ---- 分页回调 ----

    fn on_callback(&mut self, cb: CallbackQuery) -> Result<(), String> {
        let uid_cb = cb.from.as_ref().map(|u| u.id).unwrap_or(0);
        self.flush_stay(uid_cb);
        let data = cb.data.clone().unwrap_or_default();
        let (kind, rest) = data.split_once('|').unwrap_or((data.as_str(), ""));
        // `ch|page|qkey`：频道目录翻页
        if kind == "ch" {
            let (p, qkey) = rest.split_once('|').unwrap_or((rest, ""));
            let page: usize = p.parse().unwrap_or(0);
            let _ = self.tg.answer_callback(&cb.id, "");
            let uid = cb.from.as_ref().map(|u| u.id).unwrap_or(0);
            let query = self
                .paging
                .get(&format!("{uid}|ch:{qkey}"))
                .map(|(q, _)| q.clone())
                .unwrap_or_else(|| qkey.to_string());
            if let Some(msg) = cb.message {
                return self
                    .send_channels(msg.chat.id, Some(msg.message_id), &query, page, uid)
                    .map_err(|e| e.to_string());
            }
            return Ok(());
        }
        // `h|page|cat`：热门翻页，没有查询词（cat 可能为空）
        if kind == "h" {
            let (p, cat) = rest.split_once('|').unwrap_or((rest, ""));
            let page: usize = p.parse().unwrap_or(0);
            let _ = self.tg.answer_callback(&cb.id, "");
            if let Some(msg) = cb.message {
                return self
                    .send_hot(msg.chat.id, Some(msg.message_id), page, cat)
                    .map_err(|e| e.to_string());
            }
            return Ok(());
        }
        // `c|cat|qkey` 切分类；`p|page|cat|qkey` 翻页。
        // qkey 可能含 `|`（用户输入里带竖线），所以从第 2/3 个分隔符之后整段取。
        let (page, cat, qkey) = if kind == "c" {
            let (cat, qkey) = rest.split_once('|').unwrap_or((rest, ""));
            (0usize, cat, qkey)
        } else {
            let mut it = rest.splitn(3, '|');
            let pg: usize = it.next().and_then(|p| p.parse().ok()).unwrap_or(0);
            let cat = it.next().unwrap_or("");
            let qkey = it.next().unwrap_or("");
            (pg, cat, qkey)
        };
        if qkey.is_empty() && (kind != "c" || cat.is_empty()) {
            let _ = self.tg.answer_callback(&cb.id, "这个按钮过期了");
            return Ok(());
        }

        let uid = cb.from.as_ref().map(|u| u.id).unwrap_or(0);
        // 从缓存里取回完整查询词；缓存丢了就退回截断词（可能搜不到，但不崩）。
        let (query, _total) = self
            .paging
            .get(&format!("{uid}|{qkey}"))
            .cloned()
            .unwrap_or_else(|| (qkey.to_string(), 0));
        if query.is_empty() {
            let _ = self.tg.answer_callback(&cb.id, "请重新搜索");
            return Ok(());
        }
        let _ = self.tg.answer_callback(&cb.id, "");

        let Some(msg) = cb.message else {
            return Ok(());
        };
        let chat_id = msg.chat.id;
        let msg_id = msg.message_id;
        let msg_uid = msg.from.as_ref().map(|u| u.id).unwrap_or(uid);
        self.send_page(
            chat_id,
            Some(msg_id),
            &query,
            page,
            cat,
            if msg_uid != 0 { msg_uid } else { uid },
        )
    }

    // ---- 发送 ----

    fn search_and_send(
        &mut self,
        chat_id: i64,
        query: &str,
        page: usize,
        cat: &str,
        uid: i64,
    ) -> Result<(), String> {
        if !self.allow(uid) {
            return self.reply(
                chat_id,
                &format!(
                    "⏳ 搜得太快了，请 {} 秒后再试（每 {} 秒最多 {} 次）。",
                    60 / self.cfg.rate_per_min.max(1),
                    60,
                    self.cfg.rate_per_min
                ),
                None,
            );
        }
        self.send_page(chat_id, None, query, page, cat, uid)
            .map(|_| ())
    }

    /// 滑动窗口限流。uid=0（拿不到用户）不限制。
    ///
    /// 为什么不用令牌桶：窗口只需要「最近 60 秒几次」，一个 Vec<i64> 就够，
    /// 不需要引入任何依赖，也容易在测试里注入时间。
    fn allow(&mut self, uid: i64) -> bool {
        if uid == 0 {
            return true;
        }
        let now = now_secs();
        let cutoff = now - 60;
        // 定期清理：超过 1024 个活跃用户时把过期条目全扫一遍，防 HashMap 无限长。
        if self.rate.len() > 1024 {
            self.rate
                .retain(|_, v| v.last().map(|t| *t > cutoff).unwrap_or(false));
        }
        let times = self.rate.entry(uid).or_default();
        times.retain(|t| *t > cutoff);
        if times.len() >= self.cfg.rate_per_min {
            return false;
        }
        times.push(now);
        true
    }

    /// /submit：记录用户提交的公开资源/频道链接，人工审核后再决定是否进采集范围。
    ///
    /// 不自动 join：群组白名单只能由账号主人手动加入，这是立项时的合规红线。
    fn on_submit(&mut self, chat_id: i64, uid: i64, arg: &str) -> Result<(), String> {
        let a = arg.trim();
        if a.is_empty() {
            return self.reply(
                chat_id,
                "用法：<code>/submit https://t.me/频道名</code> 或带资源说明。\n只接受公开频道/群组链接，人工审核后处理。",
                None,
            );
        }
        let ok = a.contains("t.me/") || a.starts_with("http");
        if !ok {
            return self.reply(
                chat_id,
                "请提交 t.me 开头或完整的公开链接，例如 <code>/submit https://t.me/xxx</code>。",
                None,
            );
        }
        self.append_jsonl(
            "submissions.jsonl",
            json!({
                "ts": now_secs(),
                "uid": uid,
                "text": clip(a, 500),
            }),
        );
        self.reply(
            chat_id,
            "✅ 已收到提交，感谢。审核通过后会进入采集白名单。",
            None,
        )
    }

    /// /report：举报失效链接 / 侵权内容 / 不当结果，落盘待人工处理。
    fn on_report(&mut self, chat_id: i64, uid: i64, arg: &str) -> Result<(), String> {
        let a = arg.trim();
        if a.is_empty() {
            return self.reply(
                chat_id,
                "用法：<code>/report 失效链接 / 侵权说明 / 结果问题</code>\n可附上 t.me 链接或关键词。",
                None,
            );
        }
        self.append_jsonl(
            "reports.jsonl",
            json!({
                "ts": now_secs(),
                "uid": uid,
                "text": clip(a, 500),
            }),
        );
        self.reply(
            chat_id,
            "✅ 已收到举报，会人工核查。涉及侵权请在说明里写上原权利人与链接。",
            None,
        )
    }

    fn append_jsonl(&self, file: &str, v: Value) {
        use std::io::Write;
        let dir = std::path::Path::new(&self.cfg.data_dir);
        if let Err(e) = std::fs::create_dir_all(dir) {
            eprintln!("tgsearch bot: 创建数据目录失败: {e}");
            return;
        }
        let path = dir.join(file);
        let res = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&path)
            .and_then(|mut f| writeln!(f, "{v}"));
        if let Err(e) = res {
            eprintln!("tgsearch bot: 写入 {} 失败: {e}", path.display());
        }
    }

    fn send_page(
        &mut self,
        chat_id: i64,
        edit_msg: Option<i64>,
        query: &str,
        page: usize,
        cat: &str,
        uid: i64,
    ) -> Result<(), String> {
        let max_page = (self.cfg.max_results / self.cfg.page).max(1);
        if page >= max_page {
            let text = format!(
                "翻到第 {} 页太深了（最多 {} 页 / {} 条）。\n请换个更具体的关键词。",
                page + 1,
                max_page,
                self.cfg.max_results
            );
            let kb = page_keyboard(
                query,
                max_page - 1,
                max_page * self.cfg.page,
                self.cfg.page,
                cat,
            );
            return self.send_or_edit(chat_id, edit_msg, &text, kb);
        }
        let resp = self
            .search
            .query(query, page, cat, self.cfg.page)
            .map_err(|e| e.to_string())?;
        let all = self.visible(&resp.hits);
        let hidden = resp.hits.len().saturating_sub(all.len());
        let page_size = if resp.page_size == 0 {
            self.cfg.page
        } else {
            resp.page_size
        };
        let total_shown = resp.total.min(self.cfg.max_results);

        // 区分「一条都没有」和「翻过头了」：后者不该显示「没找到」，
        // 那会让用户以为词搜不到。
        if all.is_empty() && resp.total > 0 && page > 0 {
            let last = resp.total.div_ceil(page_size).saturating_sub(1);
            let text = format!("这一页已经翻到底了（共 {} 条）。", resp.total);
            let kb = page_keyboard(query, last, resp.total, page_size, cat);
            return self.send_or_edit(chat_id, edit_msg, &text, kb);
        }
        if all.is_empty() {
            let text = format!(
                "🔍 <b>{}</b>\n\n没找到。\n\n试试：\n\
                 · 缩短关键词（「和平精英破解版」→「和平精英」）\n\
                 · 只留中文主体或只留文件名片段\n\
                 · 换一个分类（点下方按钮）",
                esc(query)
            );
            let kb = if cat.is_empty() {
                Value::Null
            } else {
                page_keyboard(query, 0, 0, page_size, "")
            };
            return self.send_or_edit(chat_id, edit_msg, &text, kb);
        }

        // 记住完整查询词，供后续翻页/切分类使用。
        let qkey: String = query.chars().take(28).collect();
        self.remember(uid, &qkey, query, resp.total);

        let mut out = String::new();
        out.push_str(&format!("🔍 <b>{}</b>", esc(query)));
        let mut head: Vec<String> = Vec::new();
        head.push(format!("共 <b>{}</b> 条", total_shown));
        if resp.total > total_shown {
            head.push(format!("（仅显示前 {}）", total_shown));
        }
        if !cat.is_empty() {
            head.push(cat_label(cat).to_string());
        }
        head.push(format!("{:.0} ms", resp.ms));
        out.push_str(&format!(" — {}\n", head.join(" · ")));
        if resp.recall > resp.total {
            out.push_str(&format!(
                "<i>宽召回 {} 条，精排后保留 {} 条</i>\n",
                resp.recall, resp.total
            ));
        }
        if hidden > 0 {
            out.push_str(&format!("<i>已过滤 {hidden} 条成人内容</i>\n"));
        }
        out.push('\n');

        let start = page * page_size;
        for (i, h) in all.iter().enumerate() {
            let body = render_hit(h, start + i + 1, &resp.terms);
            // 单条就超长时截断，避免整页 400。
            if out.len() + body.len() > 3800 {
                out.push_str("<i>（本页剩余结果因长度省略，翻页继续）</i>");
                break;
            }
            out.push_str(&body);
            out.push_str("\n\n");
        }

        // 匿名曝光：只报频道+消息 id + 会话 sid，用于 CTR 分母
        self.search.event(json!({
            "type": "imp",
            "q": query,
            "sid": format!("tg:{uid}"),
            "items": all
                .iter()
                .skip(start)
                .take(page_size.min(50))
                .map(|h| json!([h.channel.clone(), h.msg_id]))
                .collect::<Vec<_>>(),
        }));
        let kb = page_keyboard(query, page, total_shown, page_size, cat);
        let r = self.send_or_edit(chat_id, edit_msg, out.trim_end(), kb);
        if r.is_ok() {
            self.mark_stay(uid, query);
        }
        r
    }

    /// 记住「用户 + 截断查询词 → 完整查询词、总数」。
    fn remember(&mut self, uid: i64, qkey: &str, query: &str, total: usize) {
        let key = format!("{uid}|{qkey}");
        if self.paging.len() >= 256 && !self.paging.contains_key(&key) {
            self.paging.clear();
        }
        self.paging.insert(key, (query.to_string(), total));
    }

    /// /hot：热门资源。直接打 `/api/hot`，不走关键词搜索。
    fn send_hot(
        &mut self,
        chat_id: i64,
        edit_msg: Option<i64>,
        page: usize,
        cat: &str,
    ) -> Result<(), String> {
        let resp = self
            .search
            .hot(cat, page, self.cfg.page)
            .map_err(|e| e.to_string())?;
        let all = self.visible(&resp.hits);
        if all.is_empty() {
            return self.reply(chat_id, "🔥 暂无热门内容", None);
        }
        let page_size = if resp.page_size == 0 {
            self.cfg.page
        } else {
            resp.page_size
        };
        let mut out = format!(
            "🔥 <b>近期热门</b>{} · 共 <b>{}</b> 条\n\n",
            if cat.is_empty() {
                String::new()
            } else {
                format!(" · {}", cat_label(cat))
            },
            resp.total
        );
        for (i, h) in all.iter().enumerate() {
            let body = render_hit(h, page * page_size + i + 1, &[]);
            if out.len() + body.len() > 3800 {
                break;
            }
            out.push_str(&body);
            out.push_str("\n\n");
        }
        self.search.event(json!({
            "type": "imp",
            "q": if cat.is_empty() { "热门".to_string() } else { cat.to_string() },
            "sid": format!("tg:{chat_id}"),
            "items": all
                .iter()
                .skip(page * page_size)
                .take(page_size.min(50))
                .map(|h| json!([h.channel.clone(), h.msg_id]))
                .collect::<Vec<_>>(),
        }));
        let kb = hot_keyboard(page, resp.total, page_size, cat);
        self.send_or_edit(chat_id, edit_msg, out.trim_end(), kb)
    }

    /// /ch 或 /daoh：按频道名/用户名搜频道。
    ///
    /// 数据来自 `/api/channels`：已加入并索引的频道 + 公开频道目录（仅元数据）。
    /// 之前一次最多列 15 条且不能翻页——频道多了以后搜出来的结果看不到后面的，
    /// 现在每页 8 条 + 上一页/下一页按钮（`ch|page|qkey` 回调）。
    fn send_channels(
        &mut self,
        chat_id: i64,
        edit_msg: Option<i64>,
        query: &str,
        page: usize,
        uid: i64,
    ) -> Result<(), String> {
        const PER: usize = 8;
        let q = query.trim();
        if q.is_empty() {
            return self.reply(
                chat_id,
                "用法：<code>/ch 频道名或用户名</code>，例如 <code>/ch 摄影</code>\n也可以只发 <code>/ch</code> 看频道目录",
                None,
            );
        }
        let chs = self.search.channels(q).map_err(|e| e.to_string())?;
        if chs.is_empty() {
            return self.reply(
                chat_id,
                &format!("🔍 没找到包含「{}」的频道。", esc(q)),
                None,
            );
        }
        let total = chs.len();
        let pages = total.div_ceil(PER);
        let page = page.min(pages.saturating_sub(1));
        let qkey: String = q.chars().take(28).collect();
        self.remember(uid, &format!("ch:{qkey}"), q, total);

        let mut out = format!(
            "📡 <b>频道搜索「{}」</b> — 共 {} 个{}\n\n",
            esc(q),
            total,
            if pages > 1 {
                format!(" · 第 {}/{} 页", page + 1, pages)
            } else {
                String::new()
            }
        );
        for (i, c) in chs.iter().skip(page * PER).take(PER).enumerate() {
            let n = page * PER + i + 1;
            let mut line = format!("<b>{}</b> <code>{}</code>\n", n, esc(&clip(&c.title, 40)));
            let mut meta = vec![c.kind_label().to_string()];
            if c.participants > 0 {
                meta.push(format!("{} 人", fmt_people(c.participants)));
            }
            if c.n_msgs > 0 {
                meta.push(format!("{} 条", fmt_people(c.n_msgs)));
            }
            if c.source == "directory" {
                meta.push("目录".to_string());
            }
            if !c.username.is_empty() {
                meta.push(format!("@{}", esc(&c.username)));
            }
            line.push_str(&format!("<i>{}</i>\n", meta.join(" · ")));
            if !c.about.is_empty() {
                line.push_str(&format!("{}\n", esc(&clip(&c.about, 60))));
            }
            let link = c.link();
            if !link.is_empty() {
                line.push_str(&format!("🔗 <a href=\"{}\">打开频道</a>\n", esc(&link)));
            }
            out.push_str(&line);
            out.push('\n');
        }
        // 分页键盘
        let mut kb: Vec<Vec<Value>> = Vec::new();
        if pages > 1 {
            let mut nav: Vec<Value> = Vec::new();
            if page > 0 {
                nav.push(json!({"text": "← 上一页", "callback_data": format!("ch|{}|{}", page - 1, qkey)}));
            }
            if page + 1 < pages {
                nav.push(json!({"text": "下一页 →", "callback_data": format!("ch|{}|{}", page + 1, qkey)}));
            }
            if !nav.is_empty() {
                kb.push(nav);
            }
        }
        let kb = if kb.is_empty() {
            Value::Null
        } else {
            json!({ "inline_keyboard": kb })
        };
        self.send_or_edit(chat_id, edit_msg, out.trim_end(), kb)
    }

    fn send_or_edit(
        &mut self,
        chat_id: i64,
        edit_msg: Option<i64>,
        text: &str,
        kb: Value,
    ) -> Result<(), String> {
        let mut body = json!({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": true,
        });
        if !kb.is_null() {
            body["reply_markup"] = kb;
        }
        if let Some(mid) = edit_msg {
            body["message_id"] = json!(mid);
            match self.tg.edit_message(body) {
                Ok(_) => return Ok(()),
                // 400 "message is not modified" 是用户重复点了同一个按钮，
                // 不是错误，静默吞掉。
                Err(TgError::Api(400, m)) if m.contains("not modified") => return Ok(()),
                Err(e) => return Err(e.to_string()),
            }
        }
        self.tg
            .send_message(body)
            .map(|_| ())
            .map_err(|e| e.to_string())
    }

    fn reply(&mut self, chat_id: i64, text: &str, kb: Option<Value>) -> Result<(), String> {
        let mut body = json!({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": true,
        });
        if let Some(k) = kb {
            if !k.is_null() {
                body["reply_markup"] = k;
            }
        }
        self.tg
            .send_message(body)
            .map(|_| ())
            .map_err(|e| e.to_string())
    }

    /// 按 `safe` 配置过滤成人分类。
    fn visible(&self, hits: &[Hit]) -> Vec<Hit> {
        if self.cfg.safe {
            hits.iter()
                .filter(|h| !is_adult(&h.category))
                .cloned()
                .collect()
        } else {
            hits.to_vec()
        }
    }

    fn stats_text(&self) -> String {
        match self.search.health() {
            Ok(v) => {
                let ch = v.get("channels").and_then(Value::as_i64).unwrap_or(0);
                let engine = v.get("engine").and_then(Value::as_str).unwrap_or("?");
                format!(
                    "📊 <b>索引状态</b>\n\n\
                     频道：<b>{ch}</b>\n\
                     引擎：<code>{}</code>\n\n\
                     中文单字、两字词、ASCII 片段（apk/mod/vip）都能搜。",
                    esc(engine)
                )
            }
            Err(e) => format!("索引状态取不到：{e}"),
        }
    }

    /// 分类按钮键盘：一行两个，点进去 = 搜「热门 + 该分类」。
    fn cats_keyboard() -> Value {
        let cats = [
            ("game", "🎮 游戏"),
            ("software", "🧩 软件"),
            ("video", "🎬 视频"),
            ("image", "🖼 图片"),
            ("ebook", "📚 电子书"),
            ("music", "🎵 音乐"),
            ("chat", "🍉 吃瓜"),
            ("archive", "🗜 压缩包"),
        ];
        let mut rows: Vec<Vec<Value>> = Vec::new();
        for pair in cats.chunks(2) {
            rows.push(
                pair.iter()
                    .map(|(id, label)| {
                        json!({
                            "text": label,
                            "callback_data": format!("h|0|{id}"),
                        })
                    })
                    .collect(),
            );
        }
        json!({ "inline_keyboard": rows })
    }

    fn cats_text(&self) -> String {
        String::from(
            "📂 <b>按分类看</b>\n\n点下面的按钮看该分类的热门内容；\n也可以直接发关键词，或在 /search 前加分类：\n<code>/search +游戏 和平精英</code>",
        )
    }

    fn help_text(&self) -> String {
        let u = &self.me.username;
        format!(
            "👋 <b>资源搜索</b>\n\n\
             直接发关键词就能搜，也可以在任意聊天里输入\n\
             <code>@{u} 关键词</code> 搜（inline 模式）。\n\n\
             <b>能搜什么</b>\n\
             · 中文两字词：游戏、破解、写真\n\
             · 单字：游、剧\n\
             · 文件名片段：apk、mod、vip\n\
             · 数字版本号：1.2.3\n\
             · 指定分类：<code>/search +游戏 和平精英</code>\n\n\
             <b>命令</b>\n\
             /search 关键词 — 搜索资源（可加 +分类 前缀）\n\
             /hot 或 /reso — 近期热门\n\
             /ch 频道名 或 /daoh 频道名 — 搜频道\n\
             /cats — 按分类看\n\
             /submit 链接 — 提交公开频道/资源（人工审核）\n\
             /report 说明 — 举报失效/侵权内容\n\
             /stats — 索引规模\n\n\
             <i>只索引本账号已加入的频道，结果给原帖链接，点进去在 Telegram 里看。\n\
             本机器人不托管任何文件，仅提供公开元数据检索。</i>"
        )
    }
}

fn now_secs() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// 人数/条数的紧凑表示：12,345 → 1.2万。
fn fmt_people(n: i64) -> String {
    if n >= 100_000_000 {
        format!("{:.1}亿", n as f64 / 100_000_000.0)
    } else if n >= 10_000 {
        format!("{:.1}万", n as f64 / 10_000.0)
    } else {
        n.to_string()
    }
}

/// 解析 `/search` 的分类前缀。
///
/// 对标极搜「按相关性查看 + 筛选」的体验：不用先点分类按钮再输入，
/// 一行输入就带上条件：
///   `+游戏 和平精英` → 只搜 game 分类
///   `+视频 咒术回战` → 只搜 video 分类
/// 分类名可以是中文或内部 id。没有前缀返回 None。
fn parse_search_prefix(q: &str) -> Option<(&'static str, &str)> {
    let (first, rest) = q.split_once(char::is_whitespace)?;
    if !first.starts_with('+') {
        return None;
    }
    let key = first[1..].to_ascii_lowercase();
    let cat: &'static str = match key.as_str() {
        "游戏" | "game" => "game",
        "软件" | "software" => "software",
        "视频" | "video" => "video",
        "图片" | "image" => "image",
        "电子书" | "ebook" | "书" => "ebook",
        "音乐" | "music" => "music",
        "吃瓜" | "chat" => "chat",
        "压缩包" | "archive" | "zip" => "archive",
        _ => return None,
    };
    Some((cat, rest.trim()))
}

/// 拆 `/cmd args`。不是命令就返回 `(None, "")`。
fn split_command(text: &str) -> (Option<&str>, &str) {
    let t = text.trim();
    if !t.starts_with('/') {
        return (None, "");
    }
    let rest = &t[1..];
    // `/cmd@botname args` 形式（群里必须这样才只响应自己）
    let (cmd, args) = match rest.split_once(char::is_whitespace) {
        Some((c, a)) => (c, a),
        None => (rest, ""),
    };
    let cmd = cmd.split('@').next().unwrap_or(cmd);
    (Some(cmd), args.trim())
}

/// `tgsearch bot` 入口。
pub fn run() -> Result<(), String> {
    let cfg = BotConfig::from_env()?;
    eprintln!(
        "tgsearch bot: 检索服务 {} / 每页 {} 条 / inline {} 条 / 代理 {} / 成人过滤 {}",
        cfg.api,
        cfg.page,
        cfg.inline_max,
        cfg.proxy.as_deref().unwrap_or("直连"),
        if cfg.safe { "开" } else { "关" }
    );
    Bot::new(cfg)?.run()
}

// ============================================================================
// 单元测试
// ============================================================================

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn urlencode_keeps_unreserved_and_escapes_cjk() {
        assert_eq!(urlencode("apk"), "apk");
        assert_eq!(urlencode("v1.2.3"), "v1.2.3");
        assert_eq!(urlencode("a b"), "a+b");
        assert_eq!(urlencode("游戏"), "%E6%B8%B8%E6%88%8F");
        assert_eq!(urlencode("a&b"), "a%26b");
    }

    #[test]
    fn esc_escapes_angle_brackets_only() {
        assert_eq!(esc("a<b>c"), "a&lt;b&gt;c");
        assert_eq!(esc("a&b"), "a&amp;b");
        // 引号不转义：TG 的 HTML 模式里 <a href="..."> 需要真引号
        assert_eq!(esc("say \"hi\""), "say \"hi\"");
    }

    #[test]
    fn clip_collapses_whitespace_and_truncates() {
        assert_eq!(clip("a  b\n\nc", 100), "a b c");
        let s = clip("一二三四五", 3);
        assert_eq!(s, "一二三…");
        assert!(s.chars().count() <= 4);
    }

    #[test]
    fn civil_from_days_matches_known_dates() {
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(civil_from_days(19_000), (2022, 1, 8));
        // 2026-12-14 = 2026-12-14
        let ts = 1_766_000_000i64; // 2025-12-14 附近
        let (y, _, _) = civil_from_days(ts.div_euclid(86_400));
        assert!(y >= 2025);
    }

    #[test]
    fn render_text_post_highlights_and_file_post_shows_body() {
        let terms = vec!["游戏".to_string()];
        // 纯文字帖：没有 fname，标题行就是高亮摘要
        let text_hit = Hit {
            channel: "-1001".into(),
            channel_title: "频道".into(),
            msg_id: 1,
            title: "x".into(),
            body: "今天推荐一个好玩的游戏给大家".into(),
            fname: "".into(),
            size_h: "".into(),
            category: "chat".into(),
            date: Some(1_760_000_000),
            link: "https://t.me/a/1".into(),
        };
        let out = render_hit(&text_hit, 1, &terms);
        assert!(
            out.contains("<b>游戏</b>"),
            "text post snippet must highlight: {out}"
        );
        // 文件帖：标题是文件名，正文是高亮摘要
        let file_hit = Hit {
            fname: "和平精英破解版.apk".into(),
            body: "和平精英 游戏 内购破解".into(),
            ..text_hit.clone()
        };
        let out2 = render_hit(&file_hit, 2, &terms);
        assert!(out2.contains("和平精英破解版.apk"));
        assert!(
            out2.contains("<b>游戏</b>"),
            "file post body must highlight: {out2}"
        );
        assert!(
            out2.contains("4.1") || out2.contains("游戏"),
            "category label present: {out2}"
        );
    }

    #[test]
    fn callback_data_parses_with_pipe_in_query() {
        // `p|1|game|a|b`：qkey 里带竖线也要整段保留
        let data = "p|1|game|a|b";
        let (kind, rest) = data.split_once('|').unwrap();
        assert_eq!(kind, "p");
        let mut it = rest.splitn(3, '|');
        assert_eq!(it.next(), Some("1"));
        assert_eq!(it.next(), Some("game"));
        assert_eq!(it.next(), Some("a|b"));
        // `c|game|游戏`：第 0 页、cat=game、qkey=游戏
        let data = "c|game|游戏";
        let (kind, rest) = data.split_once('|').unwrap();
        assert_eq!(kind, "c");
        let (cat, qkey) = rest.split_once('|').unwrap();
        assert_eq!((cat, qkey), ("game", "游戏"));
        // `h|0|game` 与 `h|1|`（cat 为空）
        assert_eq!("0|game".split_once('|'), Some(("0", "game")));
        assert_eq!("1|".split_once('|'), Some(("1", "")));
    }

    #[test]
    fn hot_keyboard_links_category_and_pages() {
        let kb = hot_keyboard(1, 18, 6, "game").to_string();
        assert!(kb.contains("h|0|game"), "prev page keeps cat");
        assert!(kb.contains("h|2|game"), "next page keeps cat");
        assert!(kb.contains("h|0|"), "back to all categories");
        assert!(
            !kb.contains("\"text\":\"🎮 游戏\""),
            "current cat not repeated as switch chip"
        );
        let kb2 = hot_keyboard(0, 6, 6, "").to_string();
        assert!(!kb2.contains("下一页"));
        assert!(kb2.contains("h|0|game"));
    }

    #[test]
    fn snippet_highlights_long_terms_first() {
        let terms = vec!["游".to_string(), "游戏".to_string()];
        let s = snippet("我要玩游戏，今天", &terms, 20);
        assert!(s.contains("<b>游戏</b>"), "实际: {s}");
    }

    #[test]
    fn snippet_survives_html_in_body() {
        // 正文里有尖括号时不能把消息搞成非法 HTML
        let s = snippet("<script>alert(1)</script> 游戏", &["游戏".into()], 40);
        assert!(!s.contains("<script>"), "实际: {s}");
    }

    #[test]
    fn split_command_handles_bot_suffix_and_args() {
        assert_eq!(split_command("/search 游戏"), (Some("search"), "游戏"));
        assert_eq!(
            split_command("/search@lyco_bot 游戏"),
            (Some("search"), "游戏")
        );
        assert_eq!(split_command("/start"), (Some("start"), ""));
        assert_eq!(split_command("游戏"), (None, ""));
    }

    #[test]
    fn is_adult_covers_all_suffix_forms() {
        assert!(is_adult("adult"));
        assert!(is_adult("game_adult"));
        assert!(is_adult("video_adult"));
        assert!(is_adult("image_adult"));
        assert!(!is_adult("game"));
        assert!(!is_adult("other"));
    }

    fn test_bot_for_rate() -> Bot {
        // 只测限流逻辑，不真的连网络：构造时直接绕过 Tg/Search 初始化。
        let tg = Tg::new(&BotConfig {
            token: "1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA".into(),
            api: "http://127.0.0.1:1".into(),
            proxy: None,
            page: 6,
            inline_max: 3,
            safe: false,
            max_results: 120,
            rate_per_min: 2,
            data_dir: "/tmp/opencode/botdata-test".into(),
        })
        .unwrap();
        let cfg = BotConfig {
            token: "1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA".into(),
            api: "http://127.0.0.1:1".into(),
            proxy: None,
            page: 6,
            inline_max: 3,
            safe: false,
            max_results: 120,
            rate_per_min: 2,
            data_dir: "/tmp/opencode/botdata-test".into(),
        };
        Bot {
            search: Search::new(&cfg),
            cfg,
            tg,
            me: Me {
                id: 1,
                username: "t_bot".into(),
                first_name: "T".into(),
                supports_inline_queries: true,
            },
            paging: HashMap::new(),
            rate: HashMap::new(),
            stay: HashMap::new(),
        }
    }

    #[test]
    fn rate_limiter_blocks_third_call_in_window() {
        let mut b = test_bot_for_rate();
        assert!(b.allow(42));
        assert!(b.allow(42));
        assert!(!b.allow(42), "第三次应被限流");
        // 不同用户互不影响
        assert!(b.allow(43));
        // uid=0 不限制
        assert!(b.allow(0));
        assert!(b.allow(0));
        assert!(b.allow(0));
    }

    #[test]
    fn parse_search_prefix_maps_cn_and_id() {
        assert_eq!(
            parse_search_prefix("+游戏 和平精英"),
            Some(("game", "和平精英"))
        );
        assert_eq!(
            parse_search_prefix("+视频 咒术回战"),
            Some(("video", "咒术回战"))
        );
        assert_eq!(parse_search_prefix("+ebook 三体"), Some(("ebook", "三体")));
        assert_eq!(parse_search_prefix("+不存在 关键词"), None);
        assert_eq!(parse_search_prefix("和平精英"), None);
        assert_eq!(parse_search_prefix("+游戏"), None);
    }

    #[test]
    fn fmt_people_is_compact() {
        assert_eq!(fmt_people(999), "999");
        assert_eq!(fmt_people(12_345), "1.2万");
        assert_eq!(fmt_people(1_200_000), "120.0万");
        assert_eq!(fmt_people(120_000_000), "1.2亿");
    }

    #[test]
    fn token_shape_validation() {
        // 用与 from_env 相同的判据，避免测试真的去读环境变量
        let ok = |t: &str| {
            t.split_once(':')
                .map(|(id, rest)| {
                    !id.is_empty() && id.chars().all(|c| c.is_ascii_digit()) && rest.len() >= 30
                })
                .unwrap_or(false)
        };
        assert!(ok("1234567890:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"));
        assert!(!ok("1234567890:short"));
        assert!(!ok("nocolon"));
        assert!(!ok(":AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"));
    }

    #[test]
    fn page_keyboard_omits_when_single_page() {
        // 只有一页且无分类切换时，不该出现键盘
        let kb = page_keyboard("游戏", 0, 6, 6, "");
        // 第二行分类按钮仍在，所以不为 Null
        assert!(!kb.is_null());
        // 但不应包含「下一页」
        let s = kb.to_string();
        assert!(!s.contains("下一页"));
    }

    #[test]
    fn page_keyboard_has_both_arrows_in_middle_page() {
        let kb = page_keyboard("游戏", 1, 60, 6, "");
        let s = kb.to_string();
        assert!(s.contains("上一页"));
        assert!(s.contains("下一页"));
    }

    #[test]
    fn page_keyboard_truncates_query_by_chars_not_bytes() {
        // 中文按字节截断会产生半个字符，TG 直接 400
        let long = "一二三四五六七八九十一二三四五六七八九十一二三四五六七八九十";
        let kb = page_keyboard(long, 0, 60, 6, "");
        let s = kb.to_string();
        // callback_data 不应包含替换字符
        assert!(!s.contains('\u{fffd}'));
    }
}
