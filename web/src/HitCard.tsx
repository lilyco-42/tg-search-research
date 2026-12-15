import { memo } from "react";
import {
  catColor,
  catLabel,
  fmtDate,
  fmtDuration,
  MIME_LABEL,
  type Hit,
} from "./api";

/** 把命中的关键词包成 <mark>，让用户在长文本里一眼看到为什么这条被搜出来 */
function highlight(text: string, terms: string[]): React.ReactNode {
  if (!text) return null;
  // 只取 2-gram 以上做高亮：单字高亮会把整段都染上色，反而看不清
  const clean = terms
    .filter((t) => t.length >= 2)
    .sort((a, b) => b.length - a.length)
    .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!clean.length) return text;
  const re = new RegExp(`(${clean.join("|")})`, "gi");
  return text.split(re).map((p, i) =>
    re.test(p) ? <mark key={i}>{p}</mark> : <span key={i}>{p}</span>,
  );
}

function Thumb({ hit }: { hit: Hit }) {
  if (hit.thumb) {
    return (
      <div className="relative h-16 w-16 shrink-0 overflow-hidden rounded-xl border border-[var(--line)] bg-[var(--panel-2)]">
        <img
          src={hit.thumb}
          alt=""
          loading="lazy"
          decoding="async"
          className="h-full w-full object-cover"
          onError={(e) => {
            const el = e.currentTarget.parentElement;
            if (el) el.textContent = MIME_LABEL[hit.mime_class] || "FILE";
          }}
        />
        {hit.duration ? (
          <span className="absolute right-0.5 bottom-0.5 rounded bg-black/72 px-1 font-mono text-[9px] text-white">
            {fmtDuration(hit.duration)}
          </span>
        ) : null}
      </div>
    );
  }
  return (
    <div
      className="flex h-16 w-16 shrink-0 flex-col items-center justify-center gap-1 rounded-xl border border-[var(--line)] bg-[var(--panel-2)]"
      style={{ color: catColor(hit.category) }}
    >
      <CatIcon category={hit.category} mimeClass={hit.mime_class} />
      <span className="text-[8.5px] font-semibold tracking-wide opacity-80">
        {(MIME_LABEL[hit.mime_class] || "FILE").slice(0, 4)}
      </span>
    </div>
  );
}

/**
 * 分类图标。没有缩略图时，一个能看出「这是什么」的图标
 * 比重复一遍体积有用得多——体积在卡片底部已经显示了。
 * 只用手写 path，不引第三方图标库（体积换不来这点收益）。
 */
function CatIcon({ category, mimeClass }: { category: string; mimeClass: string }) {
  const c = category.startsWith("game")
    ? "game"
    : category.startsWith("video")
      ? "video"
      : category.startsWith("image")
        ? "image"
        : category === "music"
          ? "music"
          : category === "ebook"
            ? "ebook"
            : mimeClass === "apk" || mimeClass === "binary"
              ? "apk"
              : category === "archive"
                ? "archive"
                : category === "chat"
                  ? "chat"
                  : "file";

  const paths: Record<string, React.ReactNode> = {
    game: (
      <>
        <rect x="2" y="7" width="20" height="11" rx="4" />
        <path d="M7 11v4M5 13h4M15.5 12.5h.01M18 15h.01" strokeLinecap="round" />
      </>
    ),
    video: (
      <>
        <rect x="2" y="5" width="14" height="14" rx="2.5" />
        <path d="M16 10l5-3v10l-5-3z" strokeLinejoin="round" />
      </>
    ),
    image: (
      <>
        <rect x="2.5" y="4.5" width="19" height="15" rx="2.5" />
        <circle cx="8" cy="10" r="1.6" />
        <path d="M3 17l5-5 4 4 3-3 6 6" strokeLinejoin="round" />
      </>
    ),
    music: (
      <>
        <path d="M9 18V6l10-2v12" strokeLinecap="round" />
        <circle cx="6.5" cy="18" r="2.5" />
        <circle cx="16.5" cy="16" r="2.5" />
      </>
    ),
    ebook: (
      <>
        <path d="M4 5.5A2.5 2.5 0 016.5 3H20v16H6.5A2.5 2.5 0 004 21.5z" />
        <path d="M20 19v2H6.5A2.5 2.5 0 014 18.5" />
      </>
    ),
    apk: (
      <>
        <rect x="3" y="3" width="18" height="18" rx="4" />
        <path d="M12 8v7M9 12.5l3 3 3-3" strokeLinecap="round" strokeLinejoin="round" />
      </>
    ),
    archive: (
      <>
        <path d="M3 7l9-4 9 4v10l-9 4-9-4z" strokeLinejoin="round" />
        <path d="M12 3v18M3 7l9 4 9-4" />
      </>
    ),
    chat: (
      <>
        <path d="M21 12a8 8 0 01-8 8H7l-4 3v-6a8 8 0 018-9h2a8 8 0 018 4z" strokeLinejoin="round" />
      </>
    ),
    file: (
      <>
        <path d="M14 3v5h5" strokeLinejoin="round" />
        <path d="M14 3H7a2 2 0 00-2 2v14a2 2 0 002 2h10a2 2 0 002-2V8z" strokeLinejoin="round" />
      </>
    ),
  };

  return (
    <svg
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      opacity="0.9"
      aria-hidden="true"
    >
      {paths[c] ?? paths.file}
    </svg>
  );
}

export const HitCard = memo(function HitCard({
  hit,
  terms,
  index,
  onOpen,
}: {
  hit: Hit;
  terms: string[];
  index: number;
  /** 点击回调：用于匿名上报点击/停留，不阻塞跳转 */
  onOpen?: () => void;
}) {
  // 卡片依次入场，最多延迟 0.35s，长列表不会等太久
  const delay = Math.min(index, 10) * 0.035;
  const title = hit.fname || hit.title || `消息 ${hit.msg_id}`;
  const isVideo = hit.mime_class === "video";

  return (
    <a
      href={hit.link_app}
      onClick={(e) => {
        // 手机：tg:// 深链直接拉起 app；桌面/无法处理时 700ms 后回退 web 链接
        e.preventDefault();
        try {
          onOpen?.();
        } catch {
          /* 埋点失败不能阻止打开 */
        }
        const t = window.setTimeout(() => {
          window.location.href = hit.link;
        }, 700);
        window.addEventListener("pagehide", () => window.clearTimeout(t), {
          once: true,
        });
        window.location.href = hit.link_app;
      }}
      className="ly-card-enter relative block overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--panel)] p-3 transition-transform duration-200 active:scale-[0.985]"
      style={{ animationDelay: `${delay}s` }}
    >
      <div className="flex gap-3">
        <Thumb hit={hit} />

        <div className="min-w-0 flex-1">
          {/* 分类徽章 + 视频规格 */}
          <div className="mb-1 flex flex-wrap items-center gap-1.5">
            <span
              className="rounded-md px-1.5 py-[1px] text-[10px] font-semibold"
              style={{
                color: catColor(hit.category),
                background: `${catColor(hit.category)}1f`,
              }}
            >
              {catLabel(hit.category)}
            </span>
            {isVideo && hit.width && hit.height ? (
              <span className="font-mono text-[9.5px] text-[var(--ink-faint)]">
                {hit.width}×{hit.height}
              </span>
            ) : null}
            {hit.date ? (
              <span className="text-[10px] text-[var(--ink-faint)]">
                {fmtDate(hit.date)}
              </span>
            ) : null}
          </div>

          <h3 className="line-clamp-2 text-[13.5px] leading-snug font-semibold text-[var(--ink)]">
            {highlight(title, terms)}
          </h3>

          {hit.body && hit.body !== hit.fname ? (
            <p className="mt-1 line-clamp-2 text-[11.5px] leading-relaxed text-[var(--ink-dim)]">
              {highlight(hit.body.slice(0, 180), terms)}
            </p>
          ) : null}

          {/* 标签：最多 4 个，超出省略 —— 手机上不能让标签占满屏 */}
          <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-1">
            {hit.size_h ? (
              <span className="rounded bg-[var(--panel-2)] px-1.5 py-[1px] font-mono text-[9.5px] text-[var(--ink-dim)]">
                {hit.size_h}
              </span>
            ) : null}
            {hit.tags.slice(0, 4).map((t) => (
              <span
                key={t}
                className="rounded bg-[var(--panel-2)] px-1.5 py-[1px] text-[9.5px] text-[var(--accent-2)]"
              >
                #{t}
              </span>
            ))}
            <span className="ml-auto truncate text-[9.5px] text-[var(--ink-faint)]">
              {hit.channel_title}
            </span>
          </div>
        </div>
      </div>
    </a>
  );
});
