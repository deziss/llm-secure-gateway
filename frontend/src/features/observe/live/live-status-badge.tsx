import { cn } from "@/lib/cn";

export type LiveMode = "connecting" | "sse" | "polling" | "paused";

const MODE_LABEL: Record<LiveMode, string> = {
  connecting: "Connecting…",
  sse: "Live · SSE",
  polling: "Live · polling",
  paused: "Paused",
};

/**
 * Shows transport status and `"Updated Ns ago"`.
 * Turns amber (`text-warn`) when data age exceeds 3x the expected interval (default 15s).
 */
export function LiveStatusBadge({
  ageSeconds,
  mode,
  expectedIntervalMs = 5_000,
}: {
  ageSeconds: number | null;
  mode: LiveMode;
  expectedIntervalMs?: number;
}) {
  const thresholdSeconds = Math.max(1, Math.round((expectedIntervalMs * 3) / 1000));
  const stale = ageSeconds !== null && ageSeconds > thresholdSeconds;

  return (
    <span
      role="status"
      aria-live="polite"
      className={cn(
        "inline-flex items-center gap-2 rounded-control border px-2 py-1 text-caption font-medium",
        stale ? "border-warn/30 bg-warn-soft text-warn" : "border-hairline bg-inset text-ink-muted",
      )}
    >
      <span
        aria-hidden
        className={cn(
          "size-2 rounded-full",
          stale
            ? "bg-warn"
            : mode === "sse"
              ? "animate-pulse bg-ok"
              : mode === "polling"
                ? "bg-warn"
                : "bg-ink-faint",
        )}
      />
      <span>{MODE_LABEL[mode]}</span>
      {ageSeconds !== null && <span className="readout">· Updated {ageSeconds}s ago</span>}
    </span>
  );
}
