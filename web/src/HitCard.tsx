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
      className="flex h-16 w-16 shrink-0 flex-col items-center justify-center gap-0.5 rounded-xl border border-[var(--line)] bg-[var(--panel-2)]"
      style={{ color: catColor(hit.category) }}
    >
      <span className="text-[10px] font-bold">
        {(MIME_LABEL[hit.mime_class] || "FILE").slice(0, 4)}
      </span>
      {hit.size_h ? (
        <span className="font-mono text-[8.5px] text-[var(--ink-faint)]">
          {hit.size_h.replace(/ /g, "")}
        </span>
      ) : null}
    </div>
  );
}

export const HitCard = memo(function HitCard({
  hit,
  terms,
  index,
}: {
  hit: Hit;
  terms: string[];
  index: number;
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
