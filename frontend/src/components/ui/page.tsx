import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

/** Page title row. One h1 per screen. */
export function PageHeader({
  title,
  description,
  actions,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-end justify-between gap-4">
      <div className="min-w-0">
        <h1 className="text-2xl font-bold tracking-tight text-ink">{title}</h1>
        {description && <p className="mt-1 text-sm text-ink-muted">{description}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

/** Vertical rhythm for a page body. */
export function Page({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("space-y-4", className)}>{children}</div>;
}

/** Shown when a list or panel has nothing yet; say what will appear and how to get it. */
export function EmptyState({
  icon,
  title,
  children,
  action,
}: {
  icon?: ReactNode;
  title: ReactNode;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="grid place-items-center gap-2 px-6 py-12 text-center">
      {icon && <div className="text-ink-faint [&_svg]:size-6">{icon}</div>}
      <p className="font-semibold text-ink">{title}</p>
      {children && <p className="max-w-md text-sm text-ink-muted">{children}</p>}
      {action && <div className="mt-2">{action}</div>}
    </div>
  );
}

/** Neutral tag (roles, scopes, engine names). Status uses StatusBadge instead. */
export function Badge({
  children,
  tone = "neutral",
  className,
}: {
  children: ReactNode;
  tone?: "neutral" | "accent" | "ok" | "warn" | "down";
  className?: string;
}) {
  const tones = {
    neutral: "bg-inset text-ink-muted",
    accent: "bg-accent text-accent-ink",
    ok: "bg-ok-soft text-ok",
    warn: "bg-warn-soft text-warn",
    down: "bg-down-soft text-down",
  };
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-control px-1.5 py-0.5 text-micro font-semibold",
        tones[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

/** Label/value pairs in a responsive grid. */
export function Stat({
  label,
  value,
  sub,
}: {
  label: ReactNode;
  value: ReactNode;
  sub?: ReactNode;
}) {
  return (
    <div className="min-w-0">
      <dt className="sign truncate text-ink-muted">{label}</dt>
      <dd className="readout mt-1 text-xl font-bold text-ink">{value}</dd>
      {sub && <dd className="mt-0.5 truncate text-caption text-ink-muted">{sub}</dd>}
    </div>
  );
}
