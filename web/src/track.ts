/**
 * 匿名行为上报（点击 / 停留 / 曝光）。
 *
 * 设计约束：
 * - 不收集任何个人信息：没有用户 id、没有 IP 落盘、没有原始事件日志；
 *   `sid` 只是本标签页的随机 id，后端仅用于 60 秒内防重与限流，不持久化。
 * - 不阻塞交互：全部走 `sendBeacon` / `keepalive fetch`，失败静默忽略。
 */
import type { Hit } from "./api";

export function sid(): string {
  try {
    const k = "tgsearch_sid";
    let v = sessionStorage.getItem(k);
    if (!v) {
      v =
        typeof crypto !== "undefined" && "randomUUID" in crypto
          ? crypto.randomUUID()
          : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
      sessionStorage.setItem(k, v);
    }
    return v;
  } catch {
    return `anon-${Math.random().toString(36).slice(2, 10)}`;
  }
}

type Event =
  | { type: "imp"; q: string; sid: string; items: [string, number][] }
  | {
      type: "click";
      q: string;
      sid: string;
      channel: string;
      msg_id: number;
      pos: number;
      dwell_ms: number;
    }
  | { type: "stay"; q: string; sid: string; ms: number; clicked: boolean };

function send(ev: Event) {
  try {
    const body = JSON.stringify(ev);
    if (typeof navigator !== "undefined" && navigator.sendBeacon) {
      const ok = navigator.sendBeacon(
        "/api/events",
        new Blob([body], { type: "application/json" }),
      );
      if (ok) return;
    }
    void fetch("/api/events", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      keepalive: true,
    }).catch(() => {});
  } catch {
    /* 埋点永不打断搜索 */
  }
}

/** 一页结果真正落进 DOM 后上报曝光。 */
export function trackImpression(q: string, hits: Hit[]) {
  if (!q.trim() || !hits.length) return;
  send({
    type: "imp",
    q: q.trim(),
    sid: sid(),
    items: hits.map((h) => [h.channel, h.msg_id] as [string, number]),
  });
}

/** 点击结果卡片：dwellMs = 本页结果展示 → 点击的毫秒数。 */
export function trackClick(q: string, h: Hit, pos: number, dwellMs: number) {
  if (!q.trim()) return;
  send({
    type: "click",
    q: q.trim(),
    sid: sid(),
    channel: h.channel,
    msg_id: h.msg_id,
    pos,
    dwell_ms: Math.max(0, Math.round(dwellMs)),
  });
}

/** 离开当前查询时上报停留时长（切词、翻页、隐藏标签页、卸载）。 */
export function trackStay(q: string, ms: number, clicked: boolean) {
  if (!q.trim() || ms < 0) return;
  send({
    type: "stay",
    q: q.trim(),
    sid: sid(),
    ms: Math.round(ms),
    clicked,
  });
}
