import type { BannerLevel } from "../generated/page-state.ts";
import type { SliceProps } from "./types.ts";

const STYLES = {
  info: { icon: "ℹ️", className: "border-(--accent) bg-white/90 dark:bg-slate-900/90" },
  success: { icon: "✅", className: "border-emerald-500 bg-emerald-50/95 dark:bg-emerald-950/90" },
  warning: { icon: "⚠️", className: "border-amber-500 bg-amber-50/95 dark:bg-amber-950/90" },
} satisfies Record<BannerLevel, { icon: string; className: string }>;

export function BannerEffect({ value, onChange }: SliceProps<"banner">) {
  if (!value) return null;
  const { icon, className } = STYLES[value.level];
  return (
    <div
      // A new banner (new id) replays the entrance animation.
      key={value.id}
      role="status"
      className={`fixed inset-x-0 top-4 z-40 mx-auto flex w-fit max-w-[min(42rem,calc(100vw-2rem))] items-center gap-3 rounded-xl border-l-4 px-4 py-3 shadow-lg backdrop-blur starting:-translate-y-4 starting:opacity-0 transition duration-300 ${className}`}
    >
      <span aria-hidden>{icon}</span>
      <p className="text-sm">{value.message}</p>
      <button
        type="button"
        onClick={() => onChange(null)}
        className="ml-2 rounded-md px-2 text-slate-500 hover:bg-black/5 hover:text-slate-900 dark:hover:bg-white/10 dark:hover:text-white"
        aria-label="Dismiss"
      >
        ×
      </button>
    </div>
  );
}
