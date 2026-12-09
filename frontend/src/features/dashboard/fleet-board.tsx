import { Search } from "lucide-react";
import { useMemo, useState } from "react";
import {
  compareSortValues,
  Pager,
  SortableTh,
  type SortState,
  toggleSort,
} from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Flap } from "@/components/ui/flap";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/cn";
import { fmtAge, fmtNumber } from "@/lib/format";
import { type BoardRow, type Platform, trackChanges } from "./fleet";
import { MoreLink } from "./panels";

type Tab = "all" | "attention" | "serving" | "idle" | Platform;

const TONE_RANK: Record<string, number> = { down: 0, warn: 1, ok: 2, idle: 3 };

function KvBar({ pct }: { pct: number | null }) {
  if (pct == null) return <span className="text-caption text-ink-faint">n/a</span>;
  const v = Math.max(0, Math.min(100, pct));
  return (
    <span className="flex items-center gap-2">
      <span className="h-2 w-14 bg-cell" role="img" aria-label={`KV cache ${Math.round(v)}%`}>
        <span
          className={cn("block h-full", v >= 90 ? "bg-warn" : "bg-ink")}
          style={{ width: `${v}%` }}
        />
      </span>
      <span className="readout w-9 whitespace-nowrap text-right text-sm">{Math.round(v)}%</span>
    </span>
  );
}

const cellNum = (v: number | null, unit = "") =>
  v == null ? <span className="text-ink-faint">—</span> : `${fmtNumber(Math.round(v))}${unit}`;

/** Which dataset the panel is showing. One panel, two views. */
type BoardView = "models" | "servers";

export function FleetBoard({
  modelRows,
  serverRows,
  loading = false,
  serverLoading = false,
}: {
  /** Per-model rows (observability stream). Undefined when they are not available at all. */
  modelRows?: BoardRow[];
  /** Per-server rows (dashboard overview). Undefined while the overview is still loading. */
  serverRows?: BoardRow[];
  /** Model rows are still loading. */
  loading?: boolean;
  /** Server rows are still loading. */
  serverLoading?: boolean;
}) {
  const [userView, setUserView] = useState<BoardView | null>(null);
  const [tab, setTab] = useState<Tab>("all");
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<SortState>(null);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(10);
  // Keep both Models and Servers tabs available whenever the board has data or is loading,
  // defaulting to Models while loading or when model rows exist, and falling back to Servers
  // only when model telemetry is unavailable.
  const hasModels = (modelRows?.length ?? 0) > 0;
  const hasServers = (serverRows?.length ?? 0) > 0;
  const switchable = hasModels || hasServers || loading || serverLoading;
  const activeView: BoardView =
    userView ?? (hasModels || loading ? "models" : hasServers ? "servers" : "models");
  const modelView = activeView === "models";
  const data = activeView === "models" ? modelRows : serverRows;
  const busy = activeView === "models" ? loading : serverLoading;
  const changes = useMemo(() => (data ? trackChanges(data) : new Map()), [data]);
  const counts: Record<Tab, number> = {
    all: data?.length ?? 0,
    attention: data?.filter((r) => r.attention).length ?? 0,
    serving: data?.filter((r) => r.serving).length ?? 0,
    idle: data?.filter((r) => !r.serving).length ?? 0,
    docker: data?.filter((r) => r.platforms.includes("docker")).length ?? 0,
    kubernetes: data?.filter((r) => r.platforms.includes("kubernetes")).length ?? 0,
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
  const needle = q.trim().toLowerCase();
  const shown = useMemo(() => {
    const filtered = (data ?? []).filter((r) => {
      switch (activeTab) {
        case "all":
          break;
        case "attention":
          if (!r.attention) return false;
          break;
        case "serving":
          if (!r.serving) return false;
          break;
        case "idle":
          if (r.serving) return false;
          break;
        default:
          if (!r.platforms.includes(activeTab)) return false;
      }
      if (!needle) return true;
      return `${r.name} ${r.detail}`.toLowerCase().includes(needle);
    });
    if (!sort) return filtered;
    const val = (r: BoardRow): string | number | null => {
      switch (sort.id) {
        case "name":
          return r.name;
        case "status":
          return TONE_RANK[r.tone] ?? 9;
        case "ttft":
          return r.ttft;
        case "kv":
          return r.kv;
        case "queue":
          return r.queue;
        case "tokS":
          return r.tokS;
        case "latency":
          return r.latency;
        case "changed":
          return changes.get(r.key) ?? null;
        default:
          return null;
      }
    };
    return [...filtered].sort((a, b) => {
      const cmp = compareSortValues(val(a), val(b), sort.desc);
      if (cmp !== 0) return cmp;
      if (sort.id === "status") {
        return compareSortValues(a.word, b.word, sort.desc) || a.name.localeCompare(b.name);
      }
      return a.name.localeCompare(b.name);
    });
  }, [data, activeTab, needle, sort, changes]);

  const handleSort = (id: string) => {
    setSort((prev) => toggleSort(prev, id));
    setPage(0);
  };

  const paged = pageSize > 0;
  const pages = paged ? Math.max(1, Math.ceil(shown.length / pageSize)) : 1;
  const current = Math.min(page, pages - 1);
  const visibleRows = paged
    ? shown.slice(current * pageSize, current * pageSize + pageSize)
    : shown;

  return (
    <section
      className="rounded-panel border border-hairline bg-raised"
      aria-labelledby="fleet-title"
    >
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-hairline px-4 py-3">
        <div className="flex items-center gap-2">
          <h2 id="fleet-title" className="sign text-sm text-ink">
            {modelView ? "Models by status" : "Servers by status"}
          </h2>
          {switchable && (
            <div
              role="tablist"
              aria-label="Switch between models and servers"
              className="flex overflow-hidden rounded-control border border-hairline"
            >
              {(
                [
                  ["models", "Models"],
                  ["servers", "Servers"],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  role="tab"
                  aria-selected={activeView === id}
                  onClick={() => {
                    setUserView(id);
                    setPage(0);
                  }}
                  className={cn(
                    "min-h-7 px-2.5 text-caption font-semibold transition-colors",
                    activeView === id
                      ? "bg-accent-soft text-accent-fg"
                      : "text-ink-muted hover:bg-inset hover:text-ink",
                    id === "servers" && "border-l border-hairline",
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
          )}
        </div>
        <div role="tablist" aria-label="Filter rows" className="flex flex-wrap gap-1">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={activeTab === t.id}
              onClick={() => {
                setTab(t.id);
                setPage(0);
              }}
              className={cn(
                "min-h-8 rounded-t-control px-3 text-sm font-semibold text-ink-muted transition-colors hover:bg-inset hover:text-ink",
                activeTab === t.id &&
                  "bg-accent-soft text-accent-fg shadow-[inset_0_-2px_var(--color-accent)]",
                t.id === "attention" && counts.attention > 0 && activeTab !== t.id && "text-warn",
              )}
            >
              {t.label} <span className="readout font-normal">{counts[t.id]}</span>
            </button>
          ))}
        </div>
      </header>

      {(data?.length ?? 0) > 0 && (
        <div className="flex items-center justify-between gap-2 border-b border-hairline px-4 py-2">
          <div className="relative w-full max-w-xs">
            <Search
              aria-hidden
              className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-ink-faint"
            />
            <Input
              type="search"
              aria-label={modelView ? "Filter models" : "Filter servers"}
              placeholder={modelView ? "Filter models or servers…" : "Filter servers…"}
              value={q}
              onChange={(e) => {
                setQ(e.target.value);
                setPage(0);
              }}
              className="h-8 pl-8 text-xs"
            />
          </div>
          {needle && (
            <span className="text-caption text-ink-muted">
              <span className="readout">{shown.length}</span> of{" "}
              <span className="readout">{data?.length ?? 0}</span>
            </span>
          )}
        </div>
      )}

      {busy && !data ? (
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
          ) : needle ? (
            `Nothing matches “${q.trim()}”.`
          ) : activeTab === "attention" ? (
            "Nothing needs attention. Every model is serving or idle."
          ) : (
            "No rows in this view."
          )}
        </p>
      ) : (
        <div className="relative overflow-x-auto lg:min-h-[40rem]">
          <table className={cn("w-full text-sm", modelView ? "min-w-[600px]" : "min-w-[420px]")}>
            <thead>
              <tr className="sign text-left text-ink-muted [&>th]:px-2.5 [&>th]:py-2.5 [&>th]:font-semibold [&>th]:whitespace-nowrap [&>th:first-child]:pl-4 [&>th:last-child]:pr-4">
                <SortableTh
                  id="name"
                  header={modelView ? "Model" : "Server"}
                  sort={sort}
                  onSort={handleSort}
                  className="h-auto px-2.5 py-2.5 font-semibold"
                />
                <SortableTh
                  id="status"
                  header="Status"
                  sort={sort}
                  onSort={handleSort}
                  className="h-auto px-2.5 py-2.5 font-semibold"
                />
                {modelView ? (
                  <>
                    <SortableTh
                      id="ttft"
                      header="TTFT p50"
                      sort={sort}
                      onSort={handleSort}
                      className="h-auto px-2.5 py-2.5 font-semibold"
                    />
                    <SortableTh
                      id="kv"
                      header="KV cache"
                      sort={sort}
                      onSort={handleSort}
                      className="h-auto px-2.5 py-2.5 font-semibold"
                    />
                    <SortableTh
                      id="queue"
                      header="Queue"
                      sort={sort}
                      onSort={handleSort}
                      align="right"
                      className="h-auto px-2.5 py-2.5 font-semibold"
                    />
                    <SortableTh
                      id="tokS"
                      header="Tok/s"
                      sort={sort}
                      onSort={handleSort}
                      align="right"
                      className="h-auto px-2.5 py-2.5 font-semibold"
                    />
                  </>
                ) : (
                  <SortableTh
                    id="latency"
                    header="Avg latency"
                    sort={sort}
                    onSort={handleSort}
                    align="right"
                    className="h-auto px-2.5 py-2.5 font-semibold"
                  />
                )}
                <SortableTh
                  id="changed"
                  header="Changed"
                  sort={sort}
                  onSort={handleSort}
                  align="right"
                  className="h-auto px-2.5 py-2.5 font-semibold"
                />
              </tr>
            </thead>
            <tbody>
              {visibleRows.map((r) => {
                const at = changes.get(r.key) ?? null;
                return (
                  <tr
                    key={r.key}
                    className="border-t border-hairline [&>td]:px-2.5 [&>td]:py-2.5 [&>td:first-child]:pl-4 [&>td:last-child]:pr-4"
                  >
                    <td className="max-w-52 lg:max-w-56">
                      <p className="truncate font-semibold text-ink">{r.name}</p>
                      <p className="truncate text-caption text-ink-muted">{r.detail}</p>
                    </td>
                    <td>
                      <Flap word={r.word} status={r.tone} label={`Status ${r.word}`} />
                    </td>
                    {modelView ? (
                      <>
                        <td className="readout whitespace-nowrap">{cellNum(r.ttft, " ms")}</td>
                        <td>
                          <KvBar pct={r.kv} />
                        </td>
                        <td className="readout whitespace-nowrap text-right">{cellNum(r.queue)}</td>
                        <td className="readout whitespace-nowrap text-right">{cellNum(r.tokS)}</td>
                      </>
                    ) : (
                      <td className="readout whitespace-nowrap text-right">
                        {cellNum(r.latency, " ms")}
                      </td>
                    )}
                    <td
                      className={cn(
                        "whitespace-nowrap text-right text-caption",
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
      {shown.length > 10 && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline px-4 py-2 text-caption text-ink-muted">
          <div className="flex items-center gap-2">
            <label htmlFor="fleet-board-ps" className="whitespace-nowrap">
              Rows per page
            </label>
            <Select
              id="fleet-board-ps"
              aria-label="Rows per page"
              className="h-7 w-20 px-2 py-0 text-xs"
              value={String(pageSize)}
              onChange={(e) => {
                setPageSize(Number(e.target.value));
                setPage(0);
              }}
            >
              <option value="10">10</option>
              <option value="15">15</option>
              <option value="25">25</option>
              <option value="0">All</option>
            </Select>
          </div>
          {pages > 1 ? (
            <div className="-my-2 -mr-4 ml-auto">
              <Pager page={current} pages={pages} total={shown.length} onPage={setPage} />
            </div>
          ) : (
            <span className="ml-auto">
              <span className="readout">{shown.length}</span> rows
            </span>
          )}
        </div>
      )}
    </section>
  );
}
