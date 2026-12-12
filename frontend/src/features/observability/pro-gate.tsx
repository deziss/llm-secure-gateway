import { Link } from "@tanstack/react-router";
import { Lock } from "lucide-react";
import type { ReactNode } from "react";
import { Badge } from "@/components/ui/page";
import type { ObsMode } from "@/features/session/api";
import { cn } from "@/lib/cn";

/** The one history range a live-only plan can read: the in-memory per-second window. */
export const LIVE_RANGE = "1s";

/** True when `value` is a history range this plan cannot read. Only `1s` is open off the full plan. */
export const rangeLocked = (mode: ObsMode, value: string): boolean =>
  mode !== "full" && value !== LIVE_RANGE;

/** The range to actually query: a locked request (stale URL, shared link) falls back to `1s`. */
export function effectiveRange<T extends string>(mode: ObsMode, requested: T): T {
  return rangeLocked(mode, requested) ? (LIVE_RANGE as T) : requested;
}

const PRO_HINT = "Part of the Pro plan";

/** Small "Pro" tag for features outside the live-only plan. */
export function ProBadge({ className }: { className?: string }) {
  return (
    <span title={PRO_HINT} className={cn("inline-flex", className)}>
      <Badge>Pro</Badge>
    </span>
  );
}

/** Callout that stands in for a Pro-only section inside an otherwise live page. */
export function LockedInline({
  title,
  children,
  className,
}: {
  title: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <div
      role="note"
      className={cn(
        "flex items-start gap-3 rounded-panel border border-hairline bg-inset p-4",
        className,
      )}
    >
      <Lock className="mt-0.5 size-4 shrink-0 text-ink-faint" aria-hidden />
      <div className="min-w-0 space-y-1">
        <p className="flex items-center gap-2 text-sm font-semibold text-ink">
          {title}
          <ProBadge />
        </p>
        {children && <p className="text-sm text-ink-muted">{children}</p>}
        <Link
          to="/settings"
          search={{ tab: "license" }}
          className="inline-block text-sm font-semibold text-accent-fg underline-offset-4 hover:underline"
        >
          See plans
        </Link>
      </div>
    </div>
  );
}

/**
 * Range buttons like `Segmented`, but ranges the plan cannot read are disabled with a lock,
 * and a Pro tag sits beside the group. On the full plan it behaves exactly like `Segmented`.
 */
export function ProRangePicker<T extends string>({
  label,
  value,
  options,
  mode,
  onChange,
}: {
  label: string;
  value: T;
  options: readonly { value: T; label: string }[];
  mode: ObsMode;
  onChange: (v: T) => void;
}) {
  const anyLocked = options.some((o) => rangeLocked(mode, o.value));
  return (
    <div className="flex items-center gap-2">
      <fieldset className="inline-flex w-fit rounded-control border border-hairline bg-inset p-0.5">
        <legend className="sr-only">{label}</legend>
        {options.map((o) => {
          const locked = rangeLocked(mode, o.value);
          return (
            <button
              key={o.value}
              type="button"
              disabled={locked}
              aria-pressed={value === o.value}
              title={locked ? PRO_HINT : undefined}
              onClick={() => {
                if (!locked) onChange(o.value);
              }}
              className={cn(
                "inline-flex h-8 min-w-10 items-center justify-center gap-1 rounded-[calc(var(--radius-control)-2px)] px-2.5 text-caption font-medium whitespace-nowrap transition-colors",
                value === o.value
                  ? "bg-accent text-accent-ink hover:bg-accent-hover hover:text-accent-ink"
                  : "text-ink-muted hover:text-ink",
                locked && "cursor-not-allowed opacity-50 hover:text-ink-muted",
              )}
            >
              {o.label}
              {locked && <Lock className="size-3" aria-hidden />}
            </button>
          );
        })}
      </fieldset>
      {anyLocked && <ProBadge />}
    </div>
  );
}
