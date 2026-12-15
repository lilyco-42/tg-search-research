export interface Hit {
  channel: string;
  channel_title: string;
  channel_username: string;
  msg_id: number;
  title: string;
  body: string;
  fname: string;
  size: number | null;
  size_h: string;
  mime: string;
  mime_class: string;
  category: string;
  date: number | null;
  duration: number | null;
  width: number | null;
  height: number | null;
  tags: string[];
  score: number;
  link: string;
  thumb: string | null;
  link_app: string;
}

export interface SearchResp {
  query: string;
  page: number;
  total: number;
  recall: number;
  ms: number;
  terms: string[];
  hits: Hit[];
  error?: string;
}

export interface StatsResp {
  messages: number;
  channels: number;
  tags: number;
  index_bytes: number;
  classes: [string, number][];
  categories: [string, number][];
  error?: string;
}

export interface ChannelInfo {
  cid: string;
  title: string;
  username: string;
  kind: string;
  participants: number;
  n_msgs: number;
  indexed?: boolean;
  /** joined = 账号已加入且已索引消息；directory = 公开频道目录（仅元数据） */
  source?: "joined" | "directory";
  about?: string;
}

export interface SuggestResp {
  queries: string[];
  learned: number;
  source: "behavior" | "default";
}

const BASE = "";

export interface SearchOpts {
  page?: number;
  cat?: string;
  file?: boolean;
  minSize?: number;
  signal?: AbortSignal;
}

export async function search(q: string, opts: SearchOpts = {}): Promise<SearchResp> {
  const p = new URLSearchParams({ q });
  if (opts.page) p.set("page", String(opts.page));
  if (opts.cat) p.set("cat", opts.cat);
  if (opts.file) p.set("file", "1");
  if (opts.minSize) p.set("min_size", String(opts.minSize));
  const r = await fetch(`${BASE}/api/search?${p}`, { signal: opts.signal });
  if (!r.ok) throw new Error((await r.text()) || `HTTP ${r.status}`);
  return (await r.json()) as SearchResp;
}

export async function stats(): Promise<StatsResp> {
  const r = await fetch(`${BASE}/api/stats`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return (await r.json()) as StatsResp;
}

/** 推荐搜索词：真实点击/搜索行为热的词优先，冷启动用种子兜底。 */
export async function suggest(limit = 8): Promise<SuggestResp> {
  const r = await fetch(`${BASE}/api/suggest?limit=${limit}`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return (await r.json()) as SuggestResp;
}

/** 频道目录：已加入频道 + 公开频道目录（元数据）。 */
export async function channels(q = ""): Promise<ChannelInfo[]> {
  const p = q.trim() ? `?q=${encodeURIComponent(q.trim())}` : "";
  const r = await fetch(`${BASE}/api/channels${p}`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return (await r.json()) as ChannelInfo[];
}

/** 分类 → 中文名 + 强调色。分类是后端给的事实，前端只负责展示。 */
export const CAT_INFO: Record<string, { label: string; color: string }> = {
  game: { label: "游戏", color: "#8b7bff" },
  game_adult: { label: "游戏·成人", color: "#b06cff" },
  software: { label: "软件", color: "#4fd1c5" },
  video: { label: "视频", color: "#ff8a5c" },
  video_adult: { label: "视频·成人", color: "#ff6b81" },
  image: { label: "图片", color: "#5cb8ff" },
  ebook: { label: "电子书", color: "#f5c451" },
  music: { label: "音乐", color: "#9ae66e" },
  news: { label: "资讯", color: "#7dd3fc" },
  chat: { label: "吃瓜", color: "#f472b6" },
  adult: { label: "成人", color: "#e879f9" },
  archive: { label: "压缩包", color: "#a3a3a3" },
  other: { label: "其他", color: "#71717a" },
};

export function catLabel(c: string): string {
  return CAT_INFO[c]?.label ?? "文件";
}
export function catColor(c: string): string {
  return CAT_INFO[c]?.color ?? "#71717a";
}

export const MIME_LABEL: Record<string, string> = {
  apk: "APK",
  archive: "压缩包",
  video: "视频",
  audio: "音频",
  image: "图片",
  doc: "文档",
  text: "文本",
  binary: "程序",
  other: "文件",
};

export function fmtSize(n: number | null): string {
  if (!n || n <= 0) return "";
  const u = ["B", "KiB", "MiB", "GiB"];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < u.length - 1) {
    v /= 1024;
    i++;
  }
  return i === 0 ? `${v} B` : `${v.toFixed(1)} ${u[i]}`;
}

export function fmtDuration(s: number | null): string {
  if (!s || s <= 0) return "";
  const m = Math.floor(s / 60);
  const sec = Math.floor(s % 60);
  return `${m}:${String(sec).padStart(2, "0")}`;
}

export function fmtDate(ts: number | null): string {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const diff = Date.now() / 1000 - ts;
  if (diff < 3600) return `${Math.max(1, Math.floor(diff / 60))} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  if (diff < 86400 * 30) return `${Math.floor(diff / 86400)} 天前`;
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
    d.getDate(),
  ).padStart(2, "0")}`;
}
