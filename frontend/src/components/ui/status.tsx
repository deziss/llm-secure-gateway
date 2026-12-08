import { cn } from "@/lib/cn";

export type Health = "ok" | "warn" | "down" | "idle" | "unknown";

const styles: Record<Health, string> = {
  ok: "bg-ok-soft text-ok",
  warn: "bg-warn-soft text-warn",
  down: "bg-down-soft text-down",
  idle: "bg-inset text-ink-muted",
  unknown: "bg-inset text-ink-faint",
};

/** Status is always a word plus a shape, never colour alone. */
export function StatusBadge({ health, label }: { health: Health; label: string }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-micro font-semibold uppercase tracking-wide",
        styles[health],
      )}
    >
      <span
        aria-hidden
        className={cn(
          "size-1.5 rounded-full bg-current",
          health === "down" && "rounded-none",
          health === "warn" && "rotate-45 rounded-none",
        )}
      />
      {label}
    </span>
  );
}
