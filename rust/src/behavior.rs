//! 点击 / 停留行为信号（“网站推荐式”排序反馈）。
//!
//! # 为什么需要它
//!
//! BM25 + 字段加权只能回答「文本有多相关」，回答不了「用户到底点不点、看了多久」。
//! 网站搜索的推荐排序通常会把**匿名行为**作为一路信号：同一个查询下被反复点击、
//! 停留时间长的结果，下一次应该更靠前；冷启动内容不扣分，只等奖励。
//!
//! # 边界（不改既定路线）
//!
//! - **不是 LTR**：没有模型、没有特征训练、没有梯度下降，只是把可解释的统计量
//!   线性加进精排，权重见 [`BEHAVIOR_WEIGHT`]。
//! - **不存个人信息**：只保留聚合计数（曝光/点击/停留毫秒），不存 IP、uid、
//!   原始事件日志；`sid` 仅在内存里用于 60 秒内防重与限流，不落盘。
//! - **不碰原文**：键就是 `(channel, msg_id)`，和索引/回表用同一套标识。
//!
//! # 统计口径
//!
//! 每个计数器带 `last_ts`，读写时按 **30 天半衰期** 做指数衰减（和新奇度的时间
//! 衰减同一个思路：老点击会慢慢失效，新点击更有意义）。不存原始事件流，因此
//! 板端 SD 卡写放大可控，内存/落盘都是 O(被点过的文档数)。
//!
//! 平滑 CTR 用 Beta(3, 97) 先验（先验 CTR=3%）：
//!
//! ```text
//! ctr = (clicks + 3 * 0.03) / (impressions + 3)
//! ```
//!
//! 这样「1 次曝光 1 次点击」不会直接飙到 100%，必须有多次曝光才逐步建立置信度。
//! 综合行为分（0..1）：
//!
//! ```text
//! behavior = 0.45 * lift(ctr_doc)
//!          + 0.20 * clamp(avg_dwell_s / 12, 0, 1)
//!          + 0.20 * clamp(ln(1+clicks) / ln(11), 0, 1)
//!          + 0.15 * lift(ctr_channel)
//!
//! lift(ctr) = clamp((ctr - 0.03) / 0.30, 0, 1)
//! ```
//!
//! `ctr_doc` 的计数是 **查询-文档对（65%）+ 文档全局（35%）** 的混合：同一个
//! 查询下的点击更相关，但全局口碑也能帮到还没人搜过的新查询。

use std::collections::HashMap;
use std::path::Path;

use serde::{Deserialize, Serialize};

/// 行为信号在最终精排分里的权重上限（behavior ∈ 0..1）。
///
/// 0.6：和新鲜度（0.6）同量级，但远低于文件名精确命中（4.0）——行为可以
/// 微调排序、帮冷启动内容让位，不能压过文本相关性本身。
pub const BEHAVIOR_WEIGHT: f64 = 0.6;

/// 计数器时间衰减半衰期（天）。
const HALF_LIFE_DAYS: f64 = 30.0;
/// CTR 平滑先验。
const PRIOR_CTR: f64 = 0.03;
/// Beta 先验强度：`(clicks + ALPHA*PRIOR) / (imp + ALPHA)`。
const CTR_ALPHA: f64 = 3.0;
/// 平均点击前停留达到这个秒数即视为“认真看了”。
const DWELL_FULL_SECS: f64 = 12.0;
/// 点击次数归一化上限。
const CLICK_FULL: f64 = 10.0;
/// 单个事件里停留/点击时间的上限（防止客户端伪造超大值）。
const MAX_DWELL_MS: f64 = 120_000.0;
const MAX_STAY_MS: f64 = 3_600_000.0;

const MAX_DOCS: usize = 30_000;
const MAX_QDOCS: usize = 60_000;
const MAX_CHANS: usize = 2_000;
const MAX_QUERIES: usize = 10_000;

/// 聚合计数器。字段都是 f64，因为衰减后会变成小数。
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize)]
pub struct Counter {
    #[serde(default)]
    pub imp: f64,
    #[serde(default)]
    pub clk: f64,
    #[serde(default)]
    pub dwell_ms: f64,
    #[serde(default)]
    pub last_ts: i64,
}

impl Counter {
    fn decayed(&self, now: i64) -> Self {
        let w = decay_factor(self.last_ts, now);
        Self {
            imp: self.imp * w,
            clk: self.clk * w,
            dwell_ms: self.dwell_ms * w,
            last_ts: now,
        }
    }

    /// 先按时间衰减旧值，再加新事件（避免陈旧计数一直累加）。
    fn touch(&mut self, now: i64) {
        if self.last_ts > 0 {
            let w = decay_factor(self.last_ts, now);
            self.imp *= w;
            self.clk *= w;
            self.dwell_ms *= w;
        }
        self.last_ts = now;
    }
}

/// 查询级统计：搜索次数（给“热门搜索”推荐用）+ 停留满意率（“存留率”）。
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize)]
pub struct QueryCounter {
    #[serde(default)]
    pub searches: f64,
    #[serde(default)]
    pub stays: f64,
    /// 停留 ≥5s 或有点击的会话数。
    #[serde(default)]
    pub satisfied: f64,
    #[serde(default)]
    pub stay_ms: f64,
    #[serde(default)]
    pub last_ts: i64,
}

impl QueryCounter {
    fn decayed(&self, now: i64) -> Self {
        let w = decay_factor(self.last_ts, now);
        Self {
            searches: self.searches * w,
            stays: self.stays * w,
            satisfied: self.satisfied * w,
            stay_ms: self.stay_ms * w,
            last_ts: now,
        }
    }

    fn touch(&mut self, now: i64) {
        if self.last_ts > 0 {
            let w = decay_factor(self.last_ts, now);
            self.searches *= w;
            self.stays *= w;
            self.satisfied *= w;
            self.stay_ms *= w;
        }
        self.last_ts = now;
    }
}

fn decay_factor(last_ts: i64, now: i64) -> f64 {
    if last_ts <= 0 || now <= last_ts {
        return 1.0;
    }
    let days = (now - last_ts) as f64 / 86_400.0;
    0.5f64.powf(days / HALF_LIFE_DAYS)
}

/// 落盘结构。故意和运行期状态分开：防重/限流的临时表不持久化。
#[derive(Debug, Default, Serialize, Deserialize)]
struct Data {
    #[serde(default)]
    docs: HashMap<String, Counter>,
    #[serde(default)]
    qdocs: HashMap<String, Counter>,
    #[serde(default)]
    chans: HashMap<String, Counter>,
    #[serde(default)]
    queries: HashMap<String, QueryCounter>,
}

/// 行为统计表（进程内 + 周期快照）。所有入口都在 `Mutex` 下访问。
#[derive(Debug, Default)]
pub struct Behavior {
    data: Data,
    dirty: bool,
    /// `(sid, kind, q, doc) -> 上次计数时间`，只做短窗防重，不落盘。
    recent: HashMap<String, i64>,
    /// `sid -> (窗口起点, 窗口内事件数)`，简单防刷，不落盘。
    rate: HashMap<String, (i64, u32)>,
}

impl Behavior {
    /// 从快照加载；文件不存在或损坏都退回空表（不阻止服务启动）。
    pub fn load(path: &Path) -> Self {
        let Ok(bytes) = std::fs::read(path) else {
            return Self::default();
        };
        match serde_json::from_slice::<Data>(&bytes) {
            Ok(data) => {
                let b = Self {
                    data,
                    dirty: false,
                    ..Self::default()
                };
                eprintln!(
                    "tgsearch: 行为库已加载（{} 文档 / {} 查询）",
                    b.data.docs.len(),
                    b.data.queries.len()
                );
                b
            }
            Err(e) => {
                eprintln!("tgsearch: 行为库 {} 解析失败，忽略: {e}", path.display());
                Self::default()
            }
        }
    }

    pub fn is_dirty(&self) -> bool {
        self.dirty
    }

    /// 原子写快照（tmp + rename）。由后台线程每 10 秒调一次。
    pub fn flush(&mut self, path: &Path) -> std::io::Result<()> {
        if !self.dirty {
            return Ok(());
        }
        self.evict();
        let bytes = serde_json::to_vec(&self.data)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let tmp = path.with_extension("json.tmp");
        std::fs::write(&tmp, &bytes)?;
        std::fs::rename(&tmp, path)?;
        self.dirty = false;
        Ok(())
    }

    fn evict(&mut self) {
        evict_counter(&mut self.data.docs, MAX_DOCS);
        evict_counter(&mut self.data.qdocs, MAX_QDOCS);
        evict_counter(&mut self.data.chans, MAX_CHANS);
        evict_query(&mut self.data.queries, MAX_QUERIES);
        let now = self.recent.values().copied().max().unwrap_or_default();
        // 只留下最近 2 分钟内的防重记录
        self.recent.retain(|_, t| now - *t <= 120);
        if self.rate.len() > 20_000 {
            self.rate.retain(|_, (t, _)| now - *t <= 60);
        }
    }

    fn allow_rate(&mut self, sid: &str, now: i64) -> bool {
        if sid.is_empty() {
            return true;
        }
        const WINDOW: i64 = 60;
        const LIMIT: u32 = 240;
        let e = self.rate.entry(sid.to_string()).or_insert((now, 0));
        if now - e.0 >= WINDOW {
            *e = (now, 0);
        }
        if e.1 >= LIMIT {
            return false;
        }
        e.1 += 1;
        true
    }

    fn allow_event(&mut self, sid: &str, key: &str, now: i64, ttl: i64) -> bool {
        if self.recent.len() > 50_000 {
            self.recent.retain(|_, t| now - *t <= 120);
        }
        let k = format!("{sid}|{key}");
        if let Some(&t) = self.recent.get(&k) {
            if now - t < ttl {
                return false;
            }
        }
        self.recent.insert(k, now);
        true
    }

    /// 记录一次结果曝光（网页在结果真正渲染后上报）。同一会话/查询/文档 60 秒内只计一次。
    pub fn record_impression(
        &mut self,
        q: &str,
        sid: &str,
        items: &[(String, i64)],
        now: i64,
    ) -> bool {
        if !self.allow_rate(sid, now) {
            return false;
        }
        let qn = norm_q(q);
        if qn.is_empty() || items.is_empty() {
            return false;
        }
        let mut any = false;
        for (cid, mid) in items.iter().take(50) {
            if *mid <= 0 || cid.is_empty() {
                continue;
            }
            let dk = doc_key(cid, *mid);
            if !self.allow_event(sid, &format!("i|{qn}|{dk}"), now, 60) {
                continue;
            }
            let d = self.data.docs.entry(dk).or_default();
            d.touch(now);
            d.imp += 1.0;

            let qk = qdoc_key(&qn, cid, *mid);
            let qd = self.data.qdocs.entry(qk).or_default();
            qd.touch(now);
            qd.imp += 1.0;

            let ch = self.data.chans.entry(cid.clone()).or_default();
            ch.touch(now);
            ch.imp += 1.0;
            any = true;
        }
        if any {
            self.dirty = true;
        }
        any
    }

    /// 记录一次点击。`dwell_ms` 是「结果展示 → 点击」的毫秒数；`pos` 只用于边界校验。
    #[allow(clippy::too_many_arguments)]
    pub fn record_click(
        &mut self,
        q: &str,
        sid: &str,
        cid: &str,
        mid: i64,
        pos: u32,
        dwell_ms: u64,
        now: i64,
    ) -> bool {
        if !self.allow_rate(sid, now) || mid <= 0 || cid.is_empty() {
            return false;
        }
        if pos > 1_000 {
            return false;
        }
        let qn = norm_q(q);
        if qn.is_empty() {
            return false;
        }
        let dk = doc_key(cid, mid);
        // 同一会话 2 秒内重复点击只算一次（双击/重定向回退）
        if !self.allow_event(sid, &format!("c|{qn}|{dk}"), now, 2) {
            return false;
        }
        let dwell = (dwell_ms as f64).clamp(0.0, MAX_DWELL_MS);

        let d = self.data.docs.entry(dk).or_default();
        d.touch(now);
        d.clk += 1.0;
        d.dwell_ms += dwell;

        let qk = qdoc_key(&qn, cid, mid);
        let qd = self.data.qdocs.entry(qk).or_default();
        qd.touch(now);
        qd.clk += 1.0;
        qd.dwell_ms += dwell;

        let ch = self.data.chans.entry(cid.to_string()).or_default();
        ch.touch(now);
        ch.clk += 1.0;
        ch.dwell_ms += dwell;

        self.dirty = true;
        true
    }

    /// 记录一次页面停留（“存留率”口径：停留 ≥5 秒或有点击视为满意）。
    pub fn record_stay(&mut self, q: &str, sid: &str, ms: u64, clicked: bool, now: i64) -> bool {
        if !self.allow_rate(sid, now) {
            return false;
        }
        let qn = norm_q(q);
        if qn.is_empty() {
            return false;
        }
        if !self.allow_event(sid, &format!("s|{qn}"), now, 3) {
            return false;
        }
        let ms = (ms as f64).clamp(0.0, MAX_STAY_MS);
        let qt = self.data.queries.entry(qn).or_default();
        qt.touch(now);
        qt.stays += 1.0;
        qt.stay_ms += ms;
        if clicked || ms >= 5_000.0 {
            qt.satisfied += 1.0;
        }
        self.dirty = true;
        true
    }

    /// 记录查询热度（用于 `/api/suggest` 的「热门搜索」推荐）。
    pub fn record_query(&mut self, q: &str, now: i64) {
        let qn = norm_q(q);
        let n = qn.chars().count();
        if !(2..=32).contains(&n) {
            return;
        }
        let qt = self.data.queries.entry(qn).or_default();
        qt.touch(now);
        qt.searches += 1.0;
        self.dirty = true;
    }

    /// 单条结果的行为分 ∈ [0, 1]。冷启动（无曝光/点击）恒为 0。
    pub fn score(&self, q: &str, cid: &str, mid: i64, now: i64) -> f64 {
        let qn = norm_q(q);
        let d = self
            .data
            .docs
            .get(&doc_key(cid, mid))
            .map(|c| c.decayed(now))
            .unwrap_or_default();
        let qd = self
            .data
            .qdocs
            .get(&qdoc_key(&qn, cid, mid))
            .map(|c| c.decayed(now))
            .unwrap_or_default();
        let ch = self
            .data
            .chans
            .get(cid)
            .map(|c| c.decayed(now))
            .unwrap_or_default();

        // 查询-文档对 65% + 文档全局 35%
        let (imp, clk, dwell_ms) = blend(qd, d, 0.65);
        let ctr_doc = smoothed_ctr(clk, imp);
        let ctr_ch = smoothed_ctr(ch.clk, ch.imp);
        let lift = |c: f64| ((c - PRIOR_CTR) / 0.30).clamp(0.0, 1.0);
        let dwell_s = if clk > 0.0 {
            dwell_ms / clk / 1000.0
        } else {
            0.0
        };
        let dwell_n = (dwell_s / DWELL_FULL_SECS).clamp(0.0, 1.0);
        let click_n = if clk > 0.0 {
            ((1.0 + clk).ln() / (1.0 + CLICK_FULL).ln()).clamp(0.0, 1.0)
        } else {
            0.0
        };
        (0.45 * lift(ctr_doc) + 0.20 * dwell_n + 0.20 * click_n + 0.15 * lift(ctr_ch))
            .clamp(0.0, 1.0)
    }

    /// 热门搜索词：按近 30 天衰减后的搜索次数排序。
    pub fn suggest(&self, limit: usize, now: i64) -> Vec<String> {
        let mut v: Vec<(f64, String)> = self
            .data
            .queries
            .iter()
            .map(|(q, c)| (c.decayed(now).searches, q.clone()))
            .filter(|(s, q)| *s > 0.0 && q.chars().count() >= 2 && q.chars().count() <= 16)
            .collect();
        v.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.1.cmp(&b.1))
        });
        v.into_iter()
            .take(limit.clamp(1, 20))
            .map(|(_, q)| q)
            .collect()
    }

    /// 看板数据：总曝光/点击/CTR/平均停留、停留满意率、热门查询、点击前列文档。
    pub fn summary(&self, now: i64) -> serde_json::Value {
        let mut imp = 0.0;
        let mut clk = 0.0;
        let mut dwell = 0.0;
        let mut clicked_docs: Vec<(f64, String, f64, f64)> = Vec::new();
        for (k, c) in &self.data.docs {
            let d = c.decayed(now);
            imp += d.imp;
            clk += d.clk;
            dwell += d.dwell_ms;
            if d.clk > 0.0 {
                clicked_docs.push((d.clk, k.clone(), d.imp, d.dwell_ms));
            }
        }
        let mut stays = 0.0;
        let mut satisfied = 0.0;
        let mut stay_ms = 0.0;
        let mut query_count = 0usize;
        let mut top_queries: Vec<(f64, String)> = Vec::new();
        for (q, c) in &self.data.queries {
            let d = c.decayed(now);
            stays += d.stays;
            satisfied += d.satisfied;
            stay_ms += d.stay_ms;
            if d.searches > 0.0 {
                query_count += 1;
                top_queries.push((d.searches, q.clone()));
            }
        }
        top_queries.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.1.cmp(&b.1))
        });
        let top_queries: Vec<serde_json::Value> = top_queries
            .into_iter()
            .take(10)
            .map(|(s, q)| serde_json::json!({"q": q, "searches": round1(s)}))
            .collect();

        clicked_docs.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.1.cmp(&b.1))
        });
        let top_clicked: Vec<serde_json::Value> = clicked_docs
            .into_iter()
            .take(10)
            .map(|(c, doc, i, ms)| {
                serde_json::json!({
                    "doc": doc,
                    "clicks": round1(c),
                    "impressions": round1(i),
                    "ctr": round3(if i > 0.0 { c / i } else { 0.0 }),
                    "avg_dwell_s": round1(if c > 0.0 { ms / c / 1000.0 } else { 0.0 }),
                })
            })
            .collect();

        serde_json::json!({
            "impressions": round1(imp),
            "clicks": round1(clk),
            "ctr": round3(if imp > 0.0 { clk / imp } else { 0.0 }),
            "avg_dwell_ms": round1(if clk > 0.0 { dwell / clk } else { 0.0 }),
            "queries": query_count,
            "stays": round1(stays),
            "retention": round3(if stays > 0.0 { satisfied / stays } else { 0.0 }),
            "avg_stay_ms": round1(if stays > 0.0 { stay_ms / stays } else { 0.0 }),
            "top_queries": top_queries,
            "top_clicked": top_clicked,
            "half_life_days": HALF_LIFE_DAYS,
            "weight": BEHAVIOR_WEIGHT,
        })
    }
}

fn norm_q(q: &str) -> String {
    lilyco_search::normalize(q.trim())
        .chars()
        .take(64)
        .collect()
}

fn doc_key(cid: &str, mid: i64) -> String {
    format!("{cid}|{mid}")
}

fn qdoc_key(qn: &str, cid: &str, mid: i64) -> String {
    format!("{qn}|{cid}|{mid}")
}

fn smoothed_ctr(clk: f64, imp: f64) -> f64 {
    (clk + CTR_ALPHA * PRIOR_CTR) / (imp + CTR_ALPHA)
}

fn blend(qd: Counter, d: Counter, w: f64) -> (f64, f64, f64) {
    if qd.imp <= 0.0 && qd.clk <= 0.0 {
        (d.imp, d.clk, d.dwell_ms)
    } else {
        (
            w * qd.imp + (1.0 - w) * d.imp,
            w * qd.clk + (1.0 - w) * d.clk,
            w * qd.dwell_ms + (1.0 - w) * d.dwell_ms,
        )
    }
}

fn round1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}
fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

fn evict_counter(m: &mut HashMap<String, Counter>, max: usize) {
    if m.len() <= max {
        return;
    }
    let mut items: Vec<(i64, String)> = m.iter().map(|(k, v)| (v.last_ts, k.clone())).collect();
    items.sort_by_key(|(t, _)| *t);
    let remove = m.len() - max * 9 / 10;
    for (_, k) in items.into_iter().take(remove) {
        m.remove(&k);
    }
}

fn evict_query(m: &mut HashMap<String, QueryCounter>, max: usize) {
    if m.len() <= max {
        return;
    }
    let mut items: Vec<(i64, String)> = m.iter().map(|(k, v)| (v.last_ts, k.clone())).collect();
    items.sort_by_key(|(t, _)| *t);
    let remove = m.len() - max * 9 / 10;
    for (_, k) in items.into_iter().take(remove) {
        m.remove(&k);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cold_start_is_zero() {
        let b = Behavior::default();
        assert_eq!(b.score("游戏", "-1001", 42, 1_700_000_000), 0.0);
    }

    #[test]
    fn click_and_dwell_raise_score() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        assert!(b.record_impression("游戏", "s1", &[("-1001".to_string(), 42)], now));
        let before = b.score("游戏", "-1001", 42, now);
        assert_eq!(before, 0.0, "只有曝光没有点击不加分");
        assert!(b.record_click("游戏", "s1", "-1001", 42, 0, 15_000, now));
        let after = b.score("游戏", "-1001", 42, now);
        assert!(after > 0.5, "15s 停留的点击应显著加分，实际 {after}");
        assert!(after <= 1.0);
    }

    #[test]
    fn smoothing_prevents_single_click_from_maxing() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        b.record_impression("游戏", "s1", &[("-1001".into(), 42)], now);
        b.record_click("游戏", "s1", "-1001", 42, 0, 30_000, now);
        let one = b.score("游戏", "-1001", 42, now);
        assert!(one < 0.9, "单次点击不应到满分，实际 {one}");
        // 多次曝光 + 多次点击后置信度上升
        for i in 0..10 {
            let sid = format!("s{i}");
            b.record_impression("游戏", &sid, &[("-1001".into(), 42)], now + i + 1);
        }
        for i in 2..10 {
            let sid = format!("s{i}");
            b.record_click("游戏", &sid, "-1001", 42, 0, 30_000, now + i + 1);
        }
        let many = b.score("游戏", "-1001", 42, now + 20);
        assert!(many > one, "更多点击应提高置信度：{one} -> {many}");
    }

    #[test]
    fn dedupe_same_session_impression_and_click() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        let items = vec![("-1001".to_string(), 42)];
        assert!(b.record_impression("游戏", "s1", &items, now));
        assert!(!b.record_impression("游戏", "s1", &items, now + 5));
        assert!(b.record_click("游戏", "s1", "-1001", 42, 0, 1000, now));
        assert!(!b.record_click("游戏", "s1", "-1001", 42, 0, 1000, now + 1));
        assert_eq!(b.data.docs["-1001|42"].imp, 1.0);
        assert_eq!(b.data.docs["-1001|42"].clk, 1.0);
    }

    #[test]
    fn decay_halves_after_half_life() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        b.record_impression("游戏", "s1", &[("-1001".into(), 42)], now);
        b.record_click("游戏", "s1", "-1001", 42, 0, 12_000, now);
        let s0 = b.score("游戏", "-1001", 42, now);
        let s1 = b.score("游戏", "-1001", 42, now + 30 * 86_400);
        let s2 = b.score("游戏", "-1001", 42, now + 365 * 86_400);
        assert!(s1 > 0.0 && s1 < s0);
        assert!(s2 < s1);
        assert!((decay_factor(now, now + 30 * 86_400) - 0.5).abs() < 1e-9);
    }

    #[test]
    fn query_doc_pair_weights_same_query_higher() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        for _ in 0..3 {
            b.record_impression("游戏", "s1", &[("-1001".into(), 42)], now);
            b.data.docs.get_mut("-1001|42").unwrap().imp += 2.0;
        }
        b.record_click("游戏", "s1", "-1001", 42, 0, 10_000, now);
        let same = b.score("游戏", "-1001", 42, now);
        let other = b.score("电影", "-1001", 42, now);
        assert!(same > other, "同查询命中行为应更强：{same} vs {other}");
        assert!(other > 0.0, "全局口碑仍给新查询一点加成");
    }

    #[test]
    fn stay_retention_and_suggest() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        b.record_query("游戏", now);
        b.record_query("游戏", now + 1);
        b.record_query("电影", now + 2);
        let s = b.suggest(10, now);
        assert_eq!(s[0], "游戏");
        assert!(b.record_stay("游戏", "s1", 8_000, false, now));
        assert!(b.record_stay("电影", "s2", 1_000, false, now));
        let sum = b.summary(now);
        assert_eq!(sum["stays"], 2.0);
        assert_eq!(sum["retention"], 0.5);
    }

    #[test]
    fn persistence_roundtrip() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        b.record_impression("游戏", "s1", &[("-1001".into(), 42)], now);
        b.record_click("游戏", "s1", "-1001", 42, 0, 9_000, now);
        b.record_query("游戏", now);
        let p = std::env::temp_dir().join(format!(
            "tgsearch-behavior-test-{}-{}.json",
            std::process::id(),
            now
        ));
        b.flush(&p).unwrap();
        let b2 = Behavior::load(&p);
        let _ = std::fs::remove_file(&p);
        assert_eq!(b2.data.docs.len(), 1);
        assert_eq!(b2.data.queries.len(), 1);
        let s1 = b.score("游戏", "-1001", 42, now);
        let s2 = b2.score("游戏", "-1001", 42, now);
        assert!((s1 - s2).abs() < 1e-9);
        assert_eq!(b2.suggest(5, now), vec!["游戏".to_string()]);
    }

    #[test]
    fn oversized_dwell_is_clamped() {
        let mut b = Behavior::default();
        let now = 1_700_000_000;
        b.record_click("游戏", "s1", "-1001", 42, 0, 10_000_000, now);
        assert_eq!(b.data.docs["-1001|42"].dwell_ms, MAX_DWELL_MS);
    }
}
