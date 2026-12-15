import { useCallback, useEffect, useRef, useState } from "react";
import {
  channels,
  search,
  stats,
  suggest,
  type ChannelInfo,
  type Hit,
  type StatsResp,
} from "./api";
import { HitCard } from "./HitCard";
import { trackClick, trackImpression, trackStay } from "./track";

const SUGGEST_DEFAULT = ["游戏", "破解", "APK", "视频", "写真", "VIP", "露出", "吃瓜"];

/** 分类筛选条：点了只保留该类结果，由后端 SQL 过滤，不是前端筛 */
const CATS: [string, string][] = [
  ["", "全部"],
  ["game", "游戏"],
  ["software", "软件"],
  ["video", "视频"],
  ["image", "图片"],
  ["ebook", "电子书"],
  ["music", "音乐"],
  ["chat", "吃瓜"],
];

const DEBOUNCE = 300;
const PAGE = 20;

/**
 * 分类筛选 chip 的共享样式。
 *
 * 视觉高度保持 30px（分类条有 18 个按钮，做成 44px 会占据半屏），
 * 但用 `::after` 把**触控热区**扩到 44px —— 手指点 30px 的按钮很容易点空，
 * 这是 iOS/Android HIG 的硬要求。伪元素不参与布局，所以视觉不变。
 */
const CHIP =
  "relative min-h-[30px] rounded-lg px-2.5 text-[11.5px] transition-colors " +
  "after:absolute after:left-0 after:top-1/2 after:h-11 after:w-full " +
  "after:-translate-y-1/2 after:content-['']";

type Tab = "search" | "channels";

export default function App() {
  const [tab, setTab] = useState<Tab>("search");
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<Hit[]>([]);
  const [total, setTotal] = useState(0);
  const [ms, setMs] = useState(0);
  const [recall, setRecall] = useState(0);
  const [terms, setTerms] = useState<string[]>([]);
  const [page, setPage] = useState(0);
  const [cat, setCat] = useState("");
  const [fileOnly, setFileOnly] = useState(false);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [info, setInfo] = useState<StatsResp | null>(null);
  const [searched, setSearched] = useState(false);
  const [sugs, setSugs] = useState<string[]>(SUGGEST_DEFAULT);

  // 频道目录
  const [chQ, setChQ] = useState("");
  const [chs, setChs] = useState<ChannelInfo[]>([]);
  const [chLoading, setChLoading] = useState(false);
  const [chLoaded, setChLoaded] = useState(false);

  const abort = useRef<AbortController | null>(null);
  const timer = useRef<number | null>(null);
  const chTimer = useRef<number | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  // ---- 匿名行为埋点状态（不存任何个人身份） ----
  const shownAt = useRef(0); // 本页结果真正展示的时刻（ms）
  const clicked = useRef(false); // 当前查询下是否点过结果
  const stayQuery = useRef(""); // 正在计停留的查询词
  const staySentFor = useRef(""); // 已经为哪个「查询+展示起点」上报过
  const impKey = useRef(""); // 曝光去重 key

  useEffect(() => {
    stats().then(setInfo).catch(() => {});
    suggest(8)
      .then((r) => {
        if (r.queries?.length) setSugs(r.queries.slice(0, 8));
      })
      .catch(() => {});
  }, []);

  /** 结算上一个查询的停留时长（“存留率”口径：≥5s 或有点击算满意） */
  const flushStay = useCallback(() => {
    const qq = stayQuery.current;
    if (!qq || !shownAt.current) return;
    const key = `${qq}|${shownAt.current}`;
    if (staySentFor.current === key) return;
    staySentFor.current = key;
    trackStay(qq, Math.max(0, Date.now() - shownAt.current), clicked.current);
  }, []);

  useEffect(() => {
    const onHide = () => {
      if (document.visibilityState === "hidden") flushStay();
    };
    const onPageHide = () => flushStay();
    document.addEventListener("visibilitychange", onHide);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      document.removeEventListener("visibilitychange", onHide);
      window.removeEventListener("pagehide", onPageHide);
    };
  }, [flushStay]);

  const run = useCallback(
    async (text: string, p: number, c: string, f: boolean) => {
      const query = text.trim();
      if (!query) {
        setHits([]);
        setTotal(0);
        setSearched(false);
        setErr(null);
        return;
      }
      // 换了一个查询（不是翻页）→ 先结算上一个查询的停留
      if (query !== stayQuery.current) flushStay();
      abort.current?.abort();
      const ctl = new AbortController();
      abort.current = ctl;
      setLoading(true);
      setErr(null);
      try {
        const r = await search(query, {
          page: p,
          cat: c,
          file: f,
          signal: ctl.signal,
        });
        if (ctl.signal.aborted) return;
        setHits(r.hits);
        setTotal(r.total);
        setMs(r.ms);
        setRecall(r.recall);
        setTerms(r.terms || []);
        setSearched(true);
        setPage(p);
      } catch (e) {
        if ((e as Error).name === "AbortError") return;
        setErr((e as Error).message || "搜索失败");
      } finally {
        if (!ctl.signal.aborted) setLoading(false);
      }
    },
    [flushStay],
  );

  // 结果真正渲染后：记曝光 + 开始计停留
  useEffect(() => {
    if (!searched || loading || !hits.length || !q.trim()) return;
    const key = `${q.trim()}|${page}|${hitSig(hits)}`;
    if (impKey.current !== key) {
      impKey.current = key;
      trackImpression(q, hits);
      if (q.trim() !== stayQuery.current) {
        // 新查询开始计时
        stayQuery.current = q.trim();
        clicked.current = false;
        shownAt.current = Date.now();
        staySentFor.current = "";
      } else {
        // 同查询翻页：点击前停留按本页重新计时，点击态沿用
        shownAt.current = Date.now();
      }
    }
  }, [hits, loading, searched, q, page]);

  const onChange = (v: string) => {
    setQ(v);
    if (timer.current) window.clearTimeout(timer.current);
    if (!v.trim()) {
      flushStay();
      setHits([]);
      setTotal(0);
      setSearched(false);
      setLoading(false);
      return;
    }
    setLoading(true); // 立刻进入加载态，别等网络返回才给反馈
    timer.current = window.setTimeout(() => run(v, 0, cat, fileOnly), DEBOUNCE);
  };

  const submit = (v?: string) => {
    const t = (v ?? q).trim();
    if (!t) return;
    if (timer.current) window.clearTimeout(timer.current);
    setQ(t);
    inputRef.current?.blur();
    void run(t, 0, cat, fileOnly);
  };

  const pickCat = (c: string) => {
    setCat(c);
    if (q.trim()) void run(q, 0, c, fileOnly);
  };

  const toggleFile = () => {
    const next = !fileOnly;
    setFileOnly(next);
    if (q.trim()) void run(q, 0, cat, next);
  };

  const pickSug = (s: string) => {
    // 点推荐词用一次真实的查询：本次搜索会让 `queries`（热门搜索）也加分。
    submit(s);
  };

  /** 点击结果卡片：先报点击（带停留到点击的毫秒），再交给 HitCard 跳转 */
  const onOpenHit = (h: Hit, i: number) => {
    const qq = stayQuery.current || q.trim();
    if (!qq) return;
    const dwell = shownAt.current ? Date.now() - shownAt.current : 0;
    clicked.current = true;
    trackClick(qq, h, page * PAGE + i, dwell);
  };

  // ---- 频道目录 ----
  const loadChannels = useCallback(async (needle: string) => {
    setChLoading(true);
    try {
      const r = await channels(needle);
      setChs(r);
      setChLoaded(true);
    } catch {
      setChs([]);
    } finally {
      setChLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab !== "channels") return;
    if (chTimer.current) window.clearTimeout(chTimer.current);
    chTimer.current = window.setTimeout(() => void loadChannels(chQ), 250);
  }, [tab, chQ, loadChannels]);

  const pageCount = Math.max(1, Math.ceil(total / PAGE));

  return (
    <div className="mx-auto flex min-h-[100dvh] w-full max-w-[640px] flex-col">
      {/* 顶部进度条：loading 时才有，不确定态左右滑动 */}
      <div className="fixed inset-x-0 top-0 z-50 h-[2px] overflow-hidden">
        {loading || chLoading ? (
          <div className="ly-bar h-full w-1/4 rounded-full bg-gradient-to-r from-transparent via-[var(--accent)] to-transparent" />
        ) : null}
      </div>

      <header className="sticky top-0 z-40 bg-[var(--bg)]/92 px-4 pt-[max(14px,env(safe-area-inset-top))] pb-2.5 backdrop-blur-xl">
        <div className="mb-2.5 flex items-baseline justify-between">
          <h1 className="text-[17px] font-bold tracking-tight">
            资源搜索
            <span className="ml-1.5 text-[10px] font-normal text-[var(--ink-faint)]">
              中文单字 / 两字词 / 文件名
            </span>
          </h1>
          {info && !info.error ? (
            <span className="font-mono text-[10px] text-[var(--ink-faint)]">
              {info.channels} 频道 · {info.messages.toLocaleString()}
            </span>
          ) : null}
        </div>

        {/* 两个功能页：搜索 / 频道（触控热区 ≥44px） */}
        <div className="mb-2.5 flex gap-2">
          {(
            [
              ["search", "🔍 搜资源"],
              ["channels", "📡 频道目录"],
            ] as [Tab, string][]
          ).map(([id, label]) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              className={`min-h-[44px] flex-1 rounded-xl border text-[13px] transition-colors ${
                tab === id
                  ? "border-[var(--accent)]/60 bg-[var(--accent)]/15 font-semibold text-[var(--ink)]"
                  : "border-[var(--line)] text-[var(--ink-dim)] active:bg-[var(--panel-2)]"
              }`}
              style={{ touchAction: "manipulation" }}
            >
              {label}
            </button>
          ))}
        </div>

        {tab === "search" ? (
          <>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                submit();
              }}
              className="relative"
            >
              <div
                className="flex items-center gap-2 rounded-2xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 transition-colors focus-within:border-[var(--accent)]/60"
                style={{
                  animation: "ly-search-tilt 0.5s var(--lilyco-ease-overshoot) both",
                }}
              >
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  className="shrink-0 text-[var(--ink-faint)]"
                >
                  <circle cx="11" cy="11" r="7" />
                  <path d="M20 20l-3.5-3.5" strokeLinecap="round" />
                </svg>

                <input
                  ref={inputRef}
                  value={q}
                  onChange={(e) => onChange(e.target.value)}
                  placeholder="搜游戏、破解、apk、单字也行…"
                  enterKeyHint="search"
                  autoComplete="off"
                  autoCorrect="off"
                  spellCheck={false}
                  className="min-w-0 flex-1 bg-transparent text-[var(--ink)] outline-none placeholder:text-[var(--ink-faint)]"
                  style={{ fontSize: 16 }}
                />

                {q ? (
                  <button
                    type="button"
                    onClick={() => {
                      onChange("");
                      inputRef.current?.focus();
                    }}
                    className="shrink-0 rounded-full p-1 text-[var(--ink-faint)] active:text-[var(--ink)]"
                    aria-label="清空"
                    style={{ touchAction: "manipulation" }}
                  >
                    <svg
                      width="14"
                      height="14"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2.6"
                    >
                      <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
                    </svg>
                  </button>
                ) : (
                  <button
                    type="submit"
                    className="min-h-[44px] shrink-0 rounded-xl bg-[var(--accent)] px-3.5 text-[13px] font-semibold text-white active:opacity-80"
                    style={{ touchAction: "manipulation" }}
                  >
                    搜索
                  </button>
                )}
              </div>
            </form>

            {/* 分类筛选 */}
            <div className="mt-2 flex flex-wrap gap-1.5">
              {CATS.map(([v, label]) => {
                const on = cat === v;
                return (
                  <button
                    key={v || "all"}
                    onClick={() => pickCat(v)}
                    className={`${CHIP} ${
                      on
                        ? "bg-[var(--accent)] font-semibold text-white"
                        : "border border-[var(--line)] text-[var(--ink-dim)] active:bg-[var(--panel-2)]"
                    }`}
                    style={{ touchAction: "manipulation" }}
                  >
                    {label}
                  </button>
                );
              })}
              <button
                onClick={toggleFile}
                className={`${CHIP} ${
                  fileOnly
                    ? "bg-[var(--accent-2)] font-semibold text-black"
                    : "border border-[var(--line)] text-[var(--ink-dim)] active:bg-[var(--panel-2)]"
                }`}
                style={{ touchAction: "manipulation" }}
              >
                只看文件
              </button>
            </div>

            {/* 推荐搜索：真实行为热度优先，冷启动用种子兜底 */}
            {!searched && !q ? (
              <div className="mt-2 grid grid-cols-4 gap-2">
                {sugs.map((s) => (
                  <button
                    key={s}
                    onClick={() => pickSug(s)}
                    className="flex min-h-[44px] items-center justify-center rounded-xl border border-[var(--line)] px-2 text-[12.5px] text-[var(--ink-dim)] active:bg-[var(--panel-2)]"
                    style={{ touchAction: "manipulation" }}
                  >
                    {s}
                  </button>
                ))}
              </div>
            ) : null}

            {/* 结果统计条 */}
            {searched && !loading ? (
              <div className="mt-2 flex items-center gap-2 text-[11px] text-[var(--ink-faint)]">
                <span>
                  共 <b className="text-[var(--ink-dim)]">{total}</b> 条
                </span>
                <span className="font-mono">{ms.toFixed(0)}ms</span>
                <span className="font-mono opacity-70">召回 {recall}</span>
                {pageCount > 1 ? (
                  <span>
                    · {page + 1}/{pageCount}
                  </span>
                ) : null}
              </div>
            ) : null}
          </>
        ) : (
          <>
            <div className="relative">
              <div className="flex items-center gap-2 rounded-2xl border border-[var(--line)] bg-[var(--panel)] px-3.5 py-2.5 focus-within:border-[var(--accent)]/60">
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  className="shrink-0 text-[var(--ink-faint)]"
                >
                  <circle cx="11" cy="11" r="7" />
                  <path d="M20 20l-3.5-3.5" strokeLinecap="round" />
                </svg>
                <input
                  value={chQ}
                  onChange={(e) => setChQ(e.target.value)}
                  placeholder="搜频道名 / 用户名…"
                  enterKeyHint="search"
                  autoComplete="off"
                  autoCorrect="off"
                  spellCheck={false}
                  className="min-w-0 flex-1 bg-transparent text-[var(--ink)] outline-none placeholder:text-[var(--ink-faint)]"
                  style={{ fontSize: 16 }}
                />
                {chQ ? (
                  <button
                    type="button"
                    onClick={() => setChQ("")}
                    className="shrink-0 rounded-full p-1 text-[var(--ink-faint)] active:text-[var(--ink)]"
                    aria-label="清空"
                    style={{ touchAction: "manipulation" }}
                  >
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6">
                      <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
                    </svg>
                  </button>
                ) : null}
              </div>
            </div>
            <p className="mt-2 text-[10.5px] leading-relaxed text-[var(--ink-faint)]">
              已加入并索引消息的频道 + 公开频道目录（仅元数据，不索引消息）。点频道去 Telegram 看原频道。
            </p>
          </>
        )}
      </header>

      <main
        className="flex-1 px-4"
        style={{ paddingBottom: "calc(5rem + env(safe-area-inset-bottom))" }}
      >
        {tab === "search" ? (
          <>
            {err ? (
              <div className="mt-6 rounded-2xl border border-red-500/30 bg-red-500/10 p-4 text-[13px] text-red-300">
                {err}
              </div>
            ) : null}

            {/* 骨架屏：形状和真实卡片一致，避免加载完成时跳动 */}
            {loading && hits.length === 0 ? (
              <div className="mt-3 space-y-2.5">
                {Array.from({ length: 6 }).map((_, i) => (
                  <div
                    key={i}
                    className="flex gap-3 rounded-2xl border border-[var(--line)] p-3"
                    style={{ opacity: 1 - i * 0.12 }}
                  >
                    <div className="ly-skeleton h-16 w-16 shrink-0 rounded-xl" />
                    <div className="flex-1 space-y-2 py-0.5">
                      <div className="ly-skeleton h-3.5 w-3/4 rounded" />
                      <div className="ly-skeleton h-3 w-full rounded" />
                      <div className="ly-skeleton h-2.5 w-1/3 rounded" />
                    </div>
                  </div>
                ))}
                <div className="flex items-center justify-center gap-1.5 pt-3 text-[11px] text-[var(--ink-faint)]">
                  <span className="ly-dot h-1 w-1 rounded-full bg-[var(--accent)]" />
                  <span className="ly-dot h-1 w-1 rounded-full bg-[var(--accent)]" />
                  <span className="ly-dot h-1 w-1 rounded-full bg-[var(--accent)]" />
                  <span className="ml-1">检索中</span>
                </div>
              </div>
            ) : null}

            {hits.length > 0 ? (
              <div className="mt-3 space-y-2.5">
                {hits.map((h, i) => (
                  <HitCard
                    key={`${h.channel}:${h.msg_id}:${i}`}
                    hit={h}
                    terms={terms}
                    index={i}
                    onOpen={() => onOpenHit(h, i)}
                  />
                ))}
              </div>
            ) : null}

            {searched && !loading && !err && hits.length === 0 ? (
              <div
                className="mt-16 text-center"
                style={{ animation: "ly-fade-in 0.4s var(--lilyco-ease-decel) both" }}
              >
                <div className="mb-3 text-[38px] opacity-25">∅</div>
                <p className="text-[14px] font-medium text-[var(--ink-dim)]">
                  没找到「{q}」
                </p>
                <p className="mt-1.5 text-[12px] leading-relaxed text-[var(--ink-faint)]">
                  试试更短的关键词，或换一个分类筛选
                  <br />
                  例：搜「和平精英」比「和平精英最新版破解」更容易命中
                </p>
              </div>
            ) : null}

            {searched && pageCount > 1 && !loading ? (
              <div className="mt-5 flex items-center justify-between gap-3">
                <button
                  disabled={page === 0}
                  onClick={() => run(q, page - 1, cat, fileOnly)}
                  className="min-h-[44px] flex-1 rounded-xl border border-[var(--line)] text-[13.5px] text-[var(--ink-dim)] disabled:opacity-30 active:bg-[var(--panel-2)]"
                  style={{ touchAction: "manipulation" }}
                >
                  ← 上一页
                </button>
                <span className="font-mono text-[11px] text-[var(--ink-faint)]">
                  {page + 1} / {pageCount}
                </span>
                <button
                  disabled={page + 1 >= pageCount}
                  onClick={() => run(q, page + 1, cat, fileOnly)}
                  className="min-h-[44px] flex-1 rounded-xl border border-[var(--line)] text-[13.5px] text-[var(--ink-dim)] disabled:opacity-30 active:bg-[var(--panel-2)]"
                  style={{ touchAction: "manipulation" }}
                >
                  下一页 →
                </button>
              </div>
            ) : null}

            {!q && !searched && !loading ? (
              <div
                className="mt-12 text-center"
                style={{ animation: "ly-scale-in 0.55s var(--lilyco-ease-overshoot) both" }}
              >
                <div className="mx-auto mb-4 flex h-16 w-16 items-center justify-center rounded-2xl border border-[var(--line)] bg-[var(--panel)]">
                  <svg
                    width="24"
                    height="24"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="var(--accent)"
                    strokeWidth="1.8"
                  >
                    <circle cx="11" cy="11" r="7" />
                    <path d="M20 20l-3.5-3.5" strokeLinecap="round" />
                  </svg>
                </div>
                <p className="text-[13px] text-[var(--ink-dim)]">输入关键词开始搜索</p>
                <p className="mt-1.5 text-[11.5px] text-[var(--ink-faint)]">
                  已索引你加入的全部频道，支持中文两字词、单字、文件名片段
                </p>
              </div>
            ) : null}
          </>
        ) : (
          <>
            {chs.length > 0 ? (
              <div className="mt-3 space-y-2.5">
                {!chQ.trim() ? (
                  <p className="text-[11px] text-[var(--ink-faint)]">
                    共 <b className="text-[var(--ink-dim)]">{chs.length}</b> 个频道，按人数排序
                  </p>
                ) : null}
                {chs.map((c) => (
                  <a
                    key={`${c.source || "joined"}:${c.cid}`}
                    href={
                      c.username
                        ? `https://t.me/${c.username}`
                        : `https://t.me/c/${c.cid.replace(/^-100/, "")}`
                    }
                    target="_blank"
                    rel="noreferrer noopener"
                    className="block rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-3 active:scale-[0.99]"
                    style={{ touchAction: "manipulation" }}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <h3 className="min-w-0 flex-1 text-[13.5px] leading-snug font-semibold text-[var(--ink)]">
                        {c.title || `频道 ${c.cid}`}
                      </h3>
                      <span
                        className={`shrink-0 rounded-md px-1.5 py-[1px] text-[10px] font-semibold ${
                          c.indexed
                            ? "bg-[var(--accent)]/20 text-[var(--accent)]"
                            : "bg-[var(--panel-2)] text-[var(--ink-faint)]"
                        }`}
                      >
                        {c.indexed ? "已索引" : "目录"}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10.5px] text-[var(--ink-faint)]">
                      {c.username ? <span>@{c.username}</span> : null}
                      <span>{c.kind === "broadcast" ? "频道" : "群组"}</span>
                      {c.participants > 0 ? (
                        <span>{fmtPeople(c.participants)} 人</span>
                      ) : null}
                      {c.n_msgs > 0 ? <span>{fmtPeople(c.n_msgs)} 条</span> : null}
                    </div>
                    {c.about ? (
                      <p className="mt-1 line-clamp-2 text-[11.5px] leading-relaxed text-[var(--ink-dim)]">
                        {c.about}
                      </p>
                    ) : null}
                  </a>
                ))}
              </div>
            ) : null}

            {chLoaded && !chLoading && chs.length === 0 ? (
              <div className="mt-16 text-center text-[13px] text-[var(--ink-dim)]">
                没找到包含「{chQ}」的频道
                <p className="mt-1.5 text-[11.5px] text-[var(--ink-faint)]">
                  可以试试主题词：游戏 / 破解 / 写真 / 资源
                </p>
              </div>
            ) : null}
            {!chLoaded && chLoading ? (
              <div className="mt-3 space-y-2.5">
                {Array.from({ length: 6 }).map((_, i) => (
                  <div
                    key={i}
                    className="h-[76px] rounded-2xl border border-[var(--line)] p-3"
                  >
                    <div className="ly-skeleton h-3.5 w-1/2 rounded" />
                    <div className="ly-skeleton mt-2 h-2.5 w-1/3 rounded" />
                  </div>
                ))}
              </div>
            ) : null}
          </>
        )}
      </main>
    </div>
  );
}

function hitSig(hits: Hit[]): string {
  // 只用于曝光去重 key：同一次查询翻页/重搜同结果不重复计曝光
  return `${hits.length}:${hits[0]?.channel || ""}:${hits[0]?.msg_id || 0}`;
}

function fmtPeople(n: number): string {
  if (n >= 1e8) return `${(n / 1e8).toFixed(1)}亿`;
  if (n >= 1e4) return `${(n / 1e4).toFixed(1)}万`;
  return String(n);
}
