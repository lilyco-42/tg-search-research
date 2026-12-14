import { useCallback, useEffect, useRef, useState } from "react";
import { search, stats, type Hit, type StatsResp } from "./api";
import { HitCard } from "./HitCard";

const SUGGEST = ["游戏", "破解", "APK", "视频", "写真", "VIP", "露出", "吃瓜"];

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

export default function App() {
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

  const abort = useRef<AbortController | null>(null);
  const timer = useRef<number | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    stats().then(setInfo).catch(() => {});
  }, []);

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
    [],
  );

  const onChange = (v: string) => {
    setQ(v);
    if (timer.current) window.clearTimeout(timer.current);
    if (!v.trim()) {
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

  const pageCount = Math.max(1, Math.ceil(total / PAGE));

  return (
    <div className="mx-auto flex min-h-[100dvh] w-full max-w-[640px] flex-col">
      {/* 顶部进度条：loading 时才有，不确定态左右滑动 */}
      <div className="fixed inset-x-0 top-0 z-50 h-[2px] overflow-hidden">
        {loading ? (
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

        {/* 分类筛选：横向条，lilyco 规范要求换行网格而非隐式横向滚动导航，
            但这里是「筛选器」不是导航，用横向滚动 + 明显渐隐提示可接受；
            为稳妥起见仍用可换行布局，320px 下两行放得下。 */}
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

        {/* 快捷建议：只在没搜过时显示 */}
        {!searched && !q ? (
          <div className="mt-2 grid grid-cols-4 gap-2">
            {SUGGEST.map((s) => (
              <button
                key={s}
                onClick={() => submit(s)}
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
      </header>

      <main
        className="flex-1 px-4"
        style={{ paddingBottom: "calc(5rem + env(safe-area-inset-bottom))" }}
      >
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
      </main>
    </div>
  );
}
