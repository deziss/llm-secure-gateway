import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback, useMemo, useState } from "react";
import { RpsTrend } from "@/components/chart/rps-trend";
import { Select } from "@/components/ui/field";
import { Flap } from "@/components/ui/flap";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Segmented } from "@/components/ui/segmented";
import { Skeleton } from "@/components/ui/skeleton";
import { modelRows } from "@/features/dashboard/fleet";
import { historyQuery } from "@/features/observability/api";
import { fmtFixed } from "@/features/observability/fmt";
import { LockedPanel } from "@/features/observability/locked";
import { effectiveRange, ProRangePicker } from "@/features/observability/pro-gate";
import { type SortColumn, SortTable } from "@/features/observability/sort-table";
import { GroupsTab } from "@/features/observability/tab-hardware";
import type { LiveModel } from "@/features/observability/types";
import { LiveStatusBadge, useLiveTopic } from "@/features/observe/live/use-live-topic";
import { obsMode, useUIContext } from "@/features/session/api";
import { fmtNumber } from "@/lib/format";

const route = getRouteApi("/_admin/observe/models/");

const RANGES = [
  { value: "1s", label: "1s" },
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "24h", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
] as const;

export type ModelsRange = (typeof RANGES)[number]["value"];

const VIEW_OPTIONS = [
  { value: "models", label: "Models" },
  { value: "groups", label: "Groups" },
] as const;

const TONE_RANK: Record<string, number> = { down: 0, warn: 1, ok: 2, idle: 3 };

const num = (v: number | null | undefined, digits = 0) =>
  v == null || !Number.isFinite(v)
    ? "—"
    : v.toLocaleString(undefined, { maximumFractionDigits: digits });

export function ModelsPage() {
  const ctx = useUIContext();
  const mode = obsMode(ctx);
  const enabled = mode !== "off";
  const { view, range: requestedRange } = route.useSearch();
  // A live-only plan reads the in-memory 1s window; any other range in the URL falls back to it.
  const range = effectiveRange(mode, requestedRange);
  const navigate = route.useNavigate();

  const live = useLiveTopic(
    mode === "full"
      ? ["models", "servers", "groups", "deployments"]
      : ["models", "servers", "groups"],
    { enabled },
  );
  const hist = useQuery({
    ...historyQuery(range),
    enabled,
    // The 1s window is the per-second view: keep it ticking while it is open.
    refetchInterval: range === "1s" ? 1000 : false,
  });
  const data = live.data;
  const [serverFilter, setServerFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState<"all" | "attention" | "serving" | "idle">("all");
  const [liveQuery, setLiveQuery] = useState("");

  const setView = useCallback(
    (next: "models" | "groups") =>
      void navigate({ search: (s) => ({ ...s, view: next }), replace: true }),
    [navigate],
  );
  const setRange = useCallback(
    (next: ModelsRange) => void navigate({ search: (s) => ({ ...s, range: next }), replace: true }),
    [navigate],
  );

  const allModels = useMemo<LiveModel[]>(() => {
    const byKey = new Map<string, LiveModel>();
    const makeIdle = (server: string, model: string, serverType: string | null): LiveModel => ({
      server,
      model,
      server_type: serverType,
      rps_10s: 0,
      rps_60s: 0,
      requests_60s: 0,
      errors_60s: 0,
      waiting: 0,
      generating: 0,
      server_waiting: null,
      server_running: null,
      tok_s_throughput: null,
      tok_s_throughput_live: null,
      tok_s_decode: null,
      server_tok_s: null,
      server_rps: null,
      itl_ms: null,
      ttft_p50_ms: null,
      kv_cache_pct: null,
      inflight_bytes: 0,
      delta_s_avg: 0,
      delta_s_live: 0,
      rps_trend: null,
    });
    for (const m of (data?.models ?? []) as LiveModel[]) {
      byKey.set(`${m.server}/${m.model}`, m);
    }
    for (const hm of hist.data?.models ?? []) {
      const key = `${hm.server}/${hm.model}`;
      if (!byKey.has(key)) {
        byKey.set(key, {
          ...makeIdle(hm.server, hm.model, hm.server_type ?? null),
          rps_60s: hm.avg_rps ?? 0,
          requests_60s: hm.total_requests ?? 0,
          errors_60s: hm.errors ?? 0,
          tok_s_throughput: hm.tok_s_throughput ?? null,
          itl_ms: hm.itl_ms ?? null,
        });
      }
    }
    for (const srv of data?.servers ?? []) {
      const ext = srv as typeof srv & {
        kind?: string | null;
        models?: string[];
        model_stats?: Record<string, unknown>;
        loaded_models?: (string | { name?: string })[];
      };
      const sType = ext.server_type ?? ext.kind ?? null;
      const names = new Set<string>(ext.models ?? []);
      for (const k of Object.keys(ext.model_stats ?? {})) names.add(k);
      for (const lm of ext.loaded_models ?? []) {
        const n = typeof lm === "string" ? lm : lm?.name;
        if (n) names.add(n);
      }
      for (const mdl of names) {
        const key = `${srv.name}/${mdl}`;
        if (!byKey.has(key)) {
          byKey.set(key, makeIdle(srv.name, mdl, sType));
        }
      }
    }
    return Array.from(byKey.values());
  }, [data?.models, data?.servers, hist.data?.models]);

  const board = useMemo(
    () =>
      allModels.length > 0 || data
        ? new Map(
            modelRows({
              generated_at: data?.generated_at ?? "",
              models: allModels,
              servers: data?.servers ?? [],
              deployments: data?.deployments,
            }).map((r) => [r.key, r]),
          )
        : new Map(),
    [allModels, data],
  );

  const serverOptions = useMemo(
    () => [...new Set(allModels.map((m) => m.server))].sort(),
    [allModels],
  );
  const activeServer =
    serverFilter === "all" || serverOptions.includes(serverFilter) ? serverFilter : "all";

  const filteredModels = useMemo(() => {
    return allModels.filter((m) => {
      if (activeServer !== "all" && m.server !== activeServer) return false;
      if (statusFilter !== "all") {
        const r = board.get(`${m.server}/${m.model}`);
        if (!r) return false;
        if (statusFilter === "attention" && !r.attention) return false;
        if (statusFilter === "serving" && !r.serving) return false;
        if (statusFilter === "idle" && r.serving) return false;
      }
      return true;
    });
  }, [allModels, activeServer, statusFilter, board]);

  const filtersActive = activeServer !== "all" || statusFilter !== "all" || liveQuery.trim() !== "";

  const fleetStats = useMemo(() => {
    let active = 0;
    let attention = 0;
    let fleetRps = 0;
    let fleetErrors = 0;
    for (const m of allModels) {
      const r = board.get(`${m.server}/${m.model}`);
      if (r?.serving) active += 1;
      if (r?.attention) attention += 1;
      fleetRps += m.rps_60s || 0;
      fleetErrors += m.errors_60s || 0;
    }
    const histModels = hist.data?.models ?? [];
    const windowReqs = histModels.reduce((acc, m) => acc + (m.total_requests || 0), 0);
    const windowToks = histModels.reduce((acc, m) => acc + (m.total_tokens || 0), 0);
    return {
      total: allModels.length,
      active,
      attention,
      fleetRps,
      fleetErrors,
      windowReqs: hist.data ? windowReqs : null,
      windowToks: hist.data ? windowToks : null,
    };
  }, [allModels, board, hist.data]);

  const cols = useMemo<SortColumn<LiveModel>[]>(
    () => [
      {
        id: "status",
        header: "Status",
        value: (m) => {
          const r = board.get(`${m.server}/${m.model}`);
          return r ? (TONE_RANK[r.tone] ?? 9) : 9;
        },
        cell: (m) => {
          const r = board.get(`${m.server}/${m.model}`);
          return r ? <Flap word={r.word} status={r.tone} label={`Status ${r.word}`} /> : "—";
        },
      },
      {
        id: "server",
        header: "Server",
        value: (m) => m.server,
        cell: (m) => <span className="text-ink-muted">{m.server}</span>,
      },
      {
        id: "model",
        header: "Model",
        value: (m) => m.model,
        cell: (m) => (
          <p className="readout truncate font-semibold text-ink">
            {m.model}
            <span className="ml-1 text-caption font-normal text-ink-faint">
              {m.server_type ?? ""}
            </span>
          </p>
        ),
      },
      {
        id: "rps_10s",
        header: "RPS 10s",
        align: "right",
        value: (m) => m.rps_10s ?? 0,
        cell: (m) => <span className="readout">{fmtFixed(m.rps_10s ?? 0, 2)}</span>,
      },
      {
        id: "rps",
        header: "RPS 60s",
        align: "right",
        value: (m) => m.rps_60s,
        cell: (m) => <span className="readout">{fmtFixed(m.rps_60s, 2)}</span>,
      },
      {
        id: "errors",
        header: "Errors 60s",
        align: "right",
        value: (m) => m.errors_60s,
        cell: (m) => (
          <span className={m.errors_60s > 0 ? "readout font-semibold text-down" : "readout"}>
            {num(m.errors_60s)}
          </span>
        ),
      },
      {
        id: "waiting",
        header: "Queue",
        align: "right",
        value: (m) => m.server_waiting ?? m.waiting,
        cell: (m) => <span className="readout">{num(m.server_waiting ?? m.waiting)}</span>,
      },
      {
        id: "generating",
        header: "Running",
        align: "right",
        value: (m) => m.server_running ?? m.generating,
        cell: (m) => <span className="readout">{num(m.server_running ?? m.generating)}</span>,
      },
      {
        id: "tok_decode",
        header: "tok/s decode",
        align: "right",
        value: (m) => m.tok_s_decode ?? null,
        cell: (m) => <span className="readout">{num(m.tok_s_decode, 1)}</span>,
        className: "hidden xl:table-cell",
      },
      {
        id: "toks",
        header: "Tok/s",
        align: "right",
        value: (m) => m.server_tok_s ?? m.tok_s_throughput,
        cell: (m) => (
          <span className="readout">{num(m.server_tok_s ?? m.tok_s_throughput, 1)}</span>
        ),
      },
      {
        id: "tok_live",
        header: "tok/s live",
        align: "right",
        value: (m) => m.tok_s_throughput_live ?? 0,
        cell: (m) => <span className="readout">{num(m.tok_s_throughput_live, 1)}</span>,
        className: "hidden lg:table-cell",
      },
      {
        id: "delta_live",
        header: "Δ events/s",
        align: "right",
        value: (m) => m.delta_s_live ?? 0,
        cell: (m) => <span className="readout">{num(m.delta_s_live, 1)}</span>,
        className: "hidden xl:table-cell",
      },
      {
        id: "ttft",
        header: "TTFT p50",
        align: "right",
        value: (m) => m.ttft_p50_ms,
        cell: (m) => (
          <span className="readout">
            {m.ttft_p50_ms == null ? "—" : `${num(m.ttft_p50_ms)} ms`}
          </span>
        ),
      },
      {
        id: "server_rps",
        header: "Server RPS",
        align: "right",
        value: (m) => m.server_rps ?? null,
        cell: (m) => <span className="readout">{num(m.server_rps, 2)}</span>,
        className: "hidden lg:table-cell",
      },
      {
        id: "itl",
        header: "ITL",
        align: "right",
        value: (m) => m.itl_ms ?? null,
        cell: (m) => (
          <span className="readout">{m.itl_ms == null ? "—" : `${num(m.itl_ms)} ms`}</span>
        ),
        className: "hidden xl:table-cell",
      },
      {
        id: "kv",
        header: "KV cache",
        align: "right",
        value: (m) => m.kv_cache_pct,
        cell: (m) => (
          <span className="readout">
            {m.kv_cache_pct == null ? "—" : `${num(m.kv_cache_pct)}%`}
          </span>
        ),
      },
      {
        id: "prefix",
        header: "Prefix cache",
        align: "right",
        value: (m) => m.eff_prefix_hit_pct ?? null,
        cell: (m) => (
          <span className="readout">
            {m.eff_prefix_hit_pct == null ? "—" : `${num(m.eff_prefix_hit_pct)}%`}
          </span>
        ),
        className: "hidden lg:table-cell",
      },
      {
        id: "spec",
        header: "Spec decode",
        align: "right",
        value: (m) => m.eff_spec_accept_pct ?? null,
        cell: (m) => (
          <span className="readout">
            {m.eff_spec_accept_pct == null ? "—" : `${num(m.eff_spec_accept_pct)}%`}
          </span>
        ),
        className: "hidden xl:table-cell",
      },
      {
        id: "trend",
        header: "Trend (RPS)",
        cell: (m) => <RpsTrend points={m.rps_trend} />,
      },
    ],
    [board],
  );

  const rowKey = useCallback((m: LiveModel) => `${m.server}/${m.model}`, []);
  const searchText = useCallback(
    (m: LiveModel) => `${m.model} ${m.server} ${m.server_type ?? ""}`,
    [],
  );
  const onRowClick = useCallback(
    (m: LiveModel) =>
      void navigate({
        to: "/observe/models/$server/$model",
        params: { server: m.server, model: m.model },
        search: { timeframe: range },
      }),
    [navigate, range],
  );

  if (!enabled) {
    return (
      <Page>
        <PageHeader title="Models" description="Per-model live traffic, queues and latency." />
        <LockedPanel tier={ctx.tier} />
      </Page>
    );
  }

  return (
    <Page>
      <PageHeader
        title="Models"
        description="Per-model live traffic, saturation and historical drill-down, worst first."
        actions={
          <>
            {data && <Badge>{data.scope === "cluster" ? "cluster" : "replica"}</Badge>}
            {data?.instance && <Badge>instance {data.instance}</Badge>}
            {data && data.replicas.length > 1 && <Badge>{data.replicas.length} replicas</Badge>}
            <LiveStatusBadge ageSeconds={live.ageSeconds} mode={live.mode} />
            <ProRangePicker
              label="Time range"
              value={range}
              options={RANGES}
              mode={mode}
              onChange={setRange}
            />
          </>
        }
      />

      {live.isError && !data && (
        <EmptyState title="Live data is unavailable">
          The gateway did not return metrics. Retrying every few seconds.
        </EmptyState>
      )}

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-3 lg:grid-cols-6">
        <Stat
          label="Fleet models"
          value={data || hist.data ? fmtNumber(fleetStats.total) : "—"}
          sub={data || hist.data ? `${fleetStats.active} serving` : undefined}
        />
        <Stat
          label="Attention needed"
          value={data || hist.data ? fmtNumber(fleetStats.attention) : "—"}
          sub="DOWN / ERR / SLOW"
        />
        <Stat
          label="Fleet RPS (60s)"
          value={data || hist.data ? fmtFixed(fleetStats.fleetRps, 2) : "—"}
        />
        <Stat
          label="Errors (60s)"
          value={data || hist.data ? fmtNumber(fleetStats.fleetErrors) : "—"}
        />
        <Stat
          label={`Requests (${range})`}
          value={fleetStats.windowReqs == null ? "—" : fmtNumber(fleetStats.windowReqs)}
        />
        <Stat
          label={`Tokens (${range})`}
          value={fleetStats.windowToks == null ? "—" : fmtNumber(fleetStats.windowToks)}
        />
      </dl>

      {!data && !hist.data ? (
        !live.isError && (
          <div className="space-y-2">
            <Skeleton className="h-10" />
            <Skeleton className="h-48" />
          </div>
        )
      ) : view === "groups" ? (
        <div className="space-y-3">
          <div className="flex justify-end">
            <Segmented label="Board view" value={view} options={VIEW_OPTIONS} onChange={setView} />
          </div>
          {data ? (
            <GroupsTab live={data} />
          ) : (
            <EmptyState title="Waiting for live group data">
              Groups appear once the live stream or poll returns GPU/server data.
            </EmptyState>
          )}
        </div>
      ) : (
        <SortTable<LiveModel>
          caption="Models"
          rows={filteredModels}
          columns={cols}
          rowKey={rowKey}
          storageKey="obs.sorts.models"
          initialSort={{ id: "status", desc: false }}
          searchText={searchText}
          searchLabel="Filter models or servers…"
          toolbar={
            <div className="flex flex-wrap items-center gap-2">
              <Select
                aria-label="Server"
                className="w-40"
                value={activeServer}
                onChange={(e) => setServerFilter(e.target.value)}
              >
                <option value="all">All servers</option>
                {serverOptions.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </Select>
              <Select
                aria-label="Status"
                className="w-36"
                value={statusFilter}
                onChange={(e) =>
                  setStatusFilter(e.target.value as "all" | "attention" | "serving" | "idle")
                }
              >
                <option value="all">All statuses</option>
                <option value="attention">Attention</option>
                <option value="serving">Serving</option>
                <option value="idle">Idle</option>
              </Select>
              {filtersActive && (
                <button
                  type="button"
                  onClick={() => {
                    setServerFilter("all");
                    setStatusFilter("all");
                    setLiveQuery("");
                  }}
                  className="h-9 rounded-control border border-hairline bg-inset px-3 text-caption text-ink hover:text-ink hover:bg-accent-soft"
                >
                  Clear
                </button>
              )}
              <span className="self-center text-caption text-ink-muted" aria-live="polite">
                {filteredModels.length} of {allModels.length} models
              </span>
              <Segmented
                label="Board view"
                value={view}
                options={VIEW_OPTIONS}
                onChange={setView}
              />
            </div>
          }
          query={liveQuery}
          onQueryChange={setLiveQuery}
          onRowClick={onRowClick}
          empty={
            allModels.length > 0 ? (
              <EmptyState title="No matching models">
                Clear or adjust the filters to see models.
              </EmptyState>
            ) : (
              <EmptyState title="No models yet">
                Add a model server on the Model servers page. Models appear here once they are
                scraped.
              </EmptyState>
            )
          }
        />
      )}
    </Page>
  );
}
