import { useMemo, useState } from "react";
import { Flap } from "@/components/ui/flap";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/cn";
import { fmtAge, fmtNumber } from "@/lib/format";
import { type BoardRow, type Platform, trackChanges } from "./fleet";
import { MoreLink } from "./panels";

type Tab = "all" | "attention" | "serving" | "idle" | Platform;

function KvBar({ pct }: { pct: number | null }) {
  if (pct == null) return <span className="text-caption text-ink-faint">n/a</span>;
  const v = Math.max(0, Math.min(100, pct));
  return (
    <span className="flex items-center gap-2">
      <span className="h-2 w-20 bg-cell" role="img" aria-label={`KV cache ${Math.round(v)}%`}>
        <span
          className={cn("block h-full", v >= 90 ? "bg-warn" : "bg-ink")}
          style={{ width: `${v}%` }}
        />
      </span>
      <span className="readout w-10 text-right text-sm">{Math.round(v)}%</span>
    </span>
  );
}

const cellNum = (v: number | null, unit = "") =>
  v == null ? <span className="text-ink-faint">—</span> : `${fmtNumber(Math.round(v))}${unit}`;

export function FleetBoard({
  rows,
  perModel,
  loading,
}: {
  rows?: BoardRow[];
  /** True when rows come from the observability stream (per model), false for per-server fallback. */
  perModel: boolean;
  loading: boolean;
}) {
  const [tab, setTab] = useState<Tab>("all");
  const changes = useMemo(() => (rows ? trackChanges(rows) : new Map()), [rows]);
  const counts: Record<Tab, number> = {
    all: rows?.length ?? 0,
    attention: rows?.filter((r) => r.attention).length ?? 0,
    serving: rows?.filter((r) => r.serving).length ?? 0,
    idle: rows?.filter((r) => !r.serving).length ?? 0,
    docker: rows?.filter((r) => r.platforms.includes("docker")).length ?? 0,
    kubernetes: rows?.filter((r) => r.platforms.includes("kubernetes")).length ?? 0,
  };
  // Platform tabs only appear when at least one row runs there.
  const TABS: { id: Tab; label: string }[] = [
    { id: "all", label: "All" },
    { id: "attention", label: "Attention" },
    { id: "serving", label: "Serving" },
    { id: "idle", label: "Idle" },
    ...(counts.docker > 0 ? [{ id: "docker" as const, label: "Docker" }] : []),
    ...(counts.kubernetes > 0 ? [{ id: "kubernetes" as const, label: "Kubernetes" }] : []),
  ];
  // A platform tab that empties out (deployment removed) falls back to All.
  const activeTab = TABS.some((t) => t.id === tab) ? tab : "all";
  const shown = (rows ?? []).filter((r) => {
    switch (activeTab) {
      case "all":
        return true;
      case "attention":
        return r.attention;
      case "serving":
        return r.serving;
      case "idle":
        return !r.serving;
      default:
        return r.platforms.includes(activeTab);
    }
  });

  return (
    <section className="bg-raised" aria-labelledby="fleet-title">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-hairline px-4 py-3">
        <h2 id="fleet-title" className="sign text-sm text-ink">
          {perModel ? "Models by status" : "Servers by status"}
        </h2>
        <div role="tablist" aria-label="Filter rows" className="flex gap-1">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={activeTab === t.id}
              onClick={() => setTab(t.id)}
              className={cn(
                "min-h-9 px-3 text-sm font-semibold text-ink-muted transition-colors hover:text-ink",
                activeTab === t.id && "text-ink shadow-[inset_0_-2px_var(--color-accent)]",
                t.id === "attention" && counts.attention > 0 && activeTab !== t.id && "text-warn",
              )}
            >
              {t.label} <span className="readout font-normal">{counts[t.id]}</span>
            </button>
          ))}
        </div>
      </header>

      {loading && !rows ? (
        <div className="space-y-2 p-4">
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      ) : shown.length === 0 ? (
        <p className="px-4 py-8 text-center text-sm text-ink-muted">
          {counts.all === 0 ? (
            <>
              No model servers yet. <MoreLink href="/servers">Add a server</MoreLink>
            </>
          ) : activeTab === "attention" ? (
            "Nothing needs attention. Every model is serving or idle."
          ) : (
            "No rows in this view."
          )}
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[720px] text-sm">
            <thead>
              <tr className="sign text-left text-ink-muted [&>th]:px-4 [&>th]:py-2.5 [&>th]:font-semibold">
                <th>{perModel ? "Model" : "Server"}</th>
                <th>Status</th>
                {perModel ? (
                  <>
                    <th>TTFT p50</th>
                    <th>KV cache</th>
                    <th className="text-right">Queue</th>
                    <th className="text-right">Tok/s</th>
                  </>
                ) : (
                  <th className="text-right">Avg latency</th>
                )}
                <th className="text-right">Changed</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => {
                const at = changes.get(r.key) ?? null;
                return (
                  <tr key={r.key} className="border-t border-hairline [&>td]:px-4 [&>td]:py-3">
                    <td className="max-w-72">
                      <p className="truncate font-semibold text-ink">{r.name}</p>
                      <p className="truncate text-caption text-ink-muted">{r.detail}</p>
                    </td>
                    <td>
                      <Flap word={r.word} status={r.tone} label={`Status ${r.word}`} />
                    </td>
                    {perModel ? (
                      <>
                        <td className="readout">{cellNum(r.ttft, " ms")}</td>
                        <td>
                          <KvBar pct={r.kv} />
                        </td>
                        <td className="readout text-right">{cellNum(r.queue)}</td>
                        <td className="readout text-right">{cellNum(r.tokS)}</td>
                      </>
                    ) : (
                      <td className="readout text-right">{cellNum(r.latency, " ms")}</td>
                    )}
                    <td
                      className={cn(
                        "text-right text-caption",
                        at && r.attention ? "font-semibold text-accent-fg" : "text-ink-muted",
                      )}
                    >
                      {at ? fmtAge(at) : "—"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
