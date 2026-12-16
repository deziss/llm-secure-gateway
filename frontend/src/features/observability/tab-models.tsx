import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import type { AlignedData } from "uplot";
import { axis, barsPath, smoothPath, token, UPlotChart } from "@/components/chart/uplot-chart";
import { Dialog } from "@/components/ui/dialog";
import { Select } from "@/components/ui/field";
import { Flap } from "@/components/ui/flap";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Segmented } from "@/components/ui/segmented";
import { type BoardRow, modelRows } from "@/features/dashboard/fleet";
import { parseUtc } from "@/lib/format";
import { historyQuery, LIVE_WINDOW_S, useLiveSeries } from "./api";
import { fmtFixed } from "./fmt";
import { type SortColumn, SortTable } from "./sort-table";
import type { HistoryModel, LiveModel, ObsPayload } from "./types";

const TIMEFRAMES = [
  { value: "1s", label: "1s" },
  { value: "1m", label: "1m" },
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "12h", label: "12h" },
  { value: "24h", label: "24h" },
] as const;

const ts = (iso: string) => (parseUtc(iso)?.getTime() ?? 0) / 1000;

const num = (v: number | null | undefined, digits = 0) =>
  v == null || !Number.isFinite(v)
    ? "—"
    : v.toLocaleString(undefined, { maximumFractionDigits: digits });

const MODE_OPTIONS = [
  { value: "live", label: "Live" },
  { value: "1s", label: "1s" },
  { value: "1m", label: "1m" },
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "12h", label: "12h" },
  { value: "24h", label: "24h" },
] as const;

const TONE_RANK: Record<string, number> = { down: 0, warn: 1, ok: 2, idle: 3 };

export function ModelsTab({ live }: { live: ObsPayload }) {
  const [mode, setMode] = useState<(typeof MODE_OPTIONS)[number]["value"]>("live");
  const [picked, setPicked] = useState<{ server: string; model: string } | null>(null);
  const [serverFilter, setServerFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState<"all" | "active" | "idle" | "errors">("all");
  const [liveQuery, setLiveQuery] = useState("");
  const [histStatusFilter, setHistStatusFilter] = useState<"all" | "errors">("all");
  const board = useMemo(() => new Map(modelRows(live).map((r) => [r.key, r])), [live]);
  const hist = useQuery({
    ...historyQuery(mode === "live" ? "1m" : mode),
    enabled: mode !== "live",
    // The 1s window is the per-second view: keep it ticking while it is open.
    refetchInterval: mode === "1s" ? 1000 : false,
  });

  const histRows = hist.data?.models ?? [];
  const histServers = useMemo(() => [...new Set(histRows.map((m) => m.server))].sort(), [histRows]);
  const activeHistServer =
    serverFilter === "all" || histServers.includes(serverFilter) ? serverFilter : "all";
  const filteredHistRows = useMemo(
    () =>
      histRows.filter(
        (m) =>
          (activeHistServer === "all" || m.server === activeHistServer) &&
          (histStatusFilter === "all" || m.error_rate_pct > 0),
      ),
    [histRows, activeHistServer, histStatusFilter],
  );

  const liveServers = useMemo(
    () => [...new Set(live.models.map((m) => m.server))].sort(),
    [live.models],
  );
  const activeLiveServer =
    serverFilter === "all" || liveServers.includes(serverFilter) ? serverFilter : "all";
  const filteredLiveModels = useMemo(
    () =>
      (live.models as LiveModel[]).filter((m) => {
        if (activeLiveServer !== "all" && m.server !== activeLiveServer) return false;
        if (statusFilter !== "all") {
          const r = board.get(`${m.server}/${m.model}`);
          if (!r) return false;
          // The flap word is the single source of truth for status semantics:
          // active = running or queued (OK/SLOW), errors = ERR or server DOWN, idle = IDLE.
          if (statusFilter === "active" && r.word !== "OK" && r.word !== "SLOW") return false;
          if (statusFilter === "errors" && r.word !== "ERR" && r.word !== "DOWN") return false;
          if (statusFilter === "idle" && r.word !== "IDLE") return false;
        }
        return true;
      }),
    [live.models, activeLiveServer, statusFilter, board],
  );
  const liveFiltersActive =
    activeLiveServer !== "all" || statusFilter !== "all" || liveQuery.trim() !== "";

  const timeframe = (
    <Segmented label="Data source" value={mode} options={MODE_OPTIONS} onChange={setMode} />
  );

  if (mode !== "live") {
    return (
      <>
        <SortTable<HistoryModel>
          caption={`Models over the last ${mode}`}
          rows={filteredHistRows}
          storageKey="obs.sorts.models.history"
          initialSort={{ id: "rps", desc: true }}
          rowKey={(m) => `${m.server}/${m.model}`}
          searchText={(m) => `${m.model} ${m.server} ${m.server_type ?? ""}`}
          searchLabel="Filter models or servers…"
          toolbar={
            <div className="flex flex-wrap items-center gap-2">
              <Select
                aria-label="Server"
                className="w-40"
                value={activeHistServer}
                onChange={(e) => setServerFilter(e.target.value)}
              >
                <option value="all">All servers</option>
                {histServers.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </Select>
              <Select
                aria-label="Errors"
                className="w-36"
                value={histStatusFilter}
                onChange={(e) => setHistStatusFilter(e.target.value as "all" | "errors")}
              >
                <option value="all">All models</option>
                <option value="errors">Errors only</option>
              </Select>
              {timeframe}
            </div>
          }
          onRowClick={(m) => setPicked({ server: m.server, model: m.model })}
          columns={[
            {
              id: "model",
              header: "Model",
              value: (m) => m.model,
              cell: (m) => (
                <>
                  <p className="readout font-semibold text-ink">{m.model}</p>
                  <p className="text-caption text-ink-muted">
                    {m.server_type ?? "server"} · {m.server}
                  </p>
                </>
              ),
            },
            {
              id: "rps",
              header: "Avg RPS",
              align: "right",
              value: (m) => m.avg_rps,
              cell: (m) => <span className="readout">{fmtFixed(m.avg_rps, 2)}</span>,
            },
            {
              id: "peak",
              header: "Peak RPS",
              align: "right",
              value: (m) => m.peak_rps,
              cell: (m) => <span className="readout">{fmtFixed(m.peak_rps, 2)}</span>,
            },
            {
              id: "requests",
              header: "Requests",
              align: "right",
              value: (m) => m.total_requests,
              cell: (m) => <span className="readout">{num(m.total_requests)}</span>,
            },
            {
              id: "errors",
              header: "Error %",
              align: "right",
              value: (m) => m.error_rate_pct,
              cell: (m) => <span className="readout">{fmtFixed(m.error_rate_pct, 2)}%</span>,
            },
            {
              id: "tokens",
              header: "Tokens",
              align: "right",
              value: (m) => m.total_tokens,
              cell: (m) => <span className="readout">{num(m.total_tokens)}</span>,
            },
            {
              id: "toks",
              header: "Tok/s",
              align: "right",
              value: (m) => m.tok_s_throughput,
              cell: (m) => <span className="readout">{fmtFixed(m.tok_s_throughput, 1)}</span>,
            },
          ]}
          empty={
            hist.isLoading ? (
              <EmptyState title="Loading history">
                Pick a longer window, or wait for traffic.
              </EmptyState>
            ) : histRows.length > 0 ? (
              <EmptyState title="No matching models">
                Clear or adjust the filters to see models.
              </EmptyState>
            ) : (
              <EmptyState title="No history in this window">
                Pick a longer window, or wait for traffic.
              </EmptyState>
            )
          }
        />
        {picked && (
          <ModelDialog
            server={picked.server}
            model={picked.model}
            row={board.get(`${picked.server}/${picked.model}`)}
            onClose={() => setPicked(null)}
          />
        )}
      </>
    );
  }

  const cols: SortColumn<LiveModel>[] = [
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
      cell: (m) => (
        <span className="block max-w-40 truncate text-ink-muted" title={m.server}>
          {m.server}
        </span>
      ),
    },
    {
      id: "model",
      header: "Model",
      value: (m) => m.model,
      cell: (m) => (
        <div className="min-w-40 max-w-56">
          <p className="readout truncate font-semibold text-ink" title={m.model}>
            {m.model}
          </p>
          <p className="text-caption text-ink-muted">{m.server_type ?? "server"}</p>
        </div>
      ),
    },
    {
      id: "rps_10s",
      header: "RPS 10s",
      align: "right",
      value: (m) => m.rps_10s ?? null,
      cell: (m) => <span className="readout">{fmtFixed(m.rps_10s ?? null, 2)}</span>,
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
      cell: (m) => <span className="readout">{num(m.errors_60s)}</span>,
    },
    {
      id: "waiting",
      header: "Waiting",
      align: "right",
      value: (m) => m.waiting,
      cell: (m) => <span className="readout">{num(m.waiting)}</span>,
    },
    {
      id: "generating",
      header: "Generating",
      align: "right",
      value: (m) => m.generating,
      cell: (m) => <span className="readout">{num(m.generating)}</span>,
    },
    {
      id: "toks_decode",
      header: "tok/s decode",
      align: "right",
      value: (m) => m.tok_s_decode,
      cell: (m) => <span className="readout">{num(m.tok_s_decode, 1)}</span>,
    },
    {
      id: "toks",
      header: "tok/s total",
      align: "right",
      value: (m) => m.tok_s_throughput,
      cell: (m) => <span className="readout">{num(m.tok_s_throughput, 1)}</span>,
    },
    {
      id: "toks_live",
      header: (
        <span title="Instantaneous output tokens/s over the last 10 seconds">tok/s live</span>
      ),
      align: "right",
      value: (m) => m.tok_s_throughput_live,
      cell: (m) => <span className="readout">{num(m.tok_s_throughput_live, 1)}</span>,
    },
    {
      id: "delta_s_live",
      header: (
        <span title="SSE delta (chunk) events per second — how often the backend pushes tokens">
          &#916; events/s
        </span>
      ),
      align: "right",
      value: (m) => m.delta_s_live,
      cell: (m) => <span className="readout">{num(m.delta_s_live, 1)}</span>,
    },
    {
      id: "ttft",
      header: "TTFT p50",
      align: "right",
      value: (m) => m.ttft_p50_ms,
      cell: (m) => (
        <span className="readout">{m.ttft_p50_ms == null ? "—" : `${num(m.ttft_p50_ms)} ms`}</span>
      ),
    },
    {
      id: "server_rps",
      header: "Server RPS",
      align: "right",
      value: (m) => m.server_rps ?? null,
      cell: (m) => <span className="readout">{num(m.server_rps ?? null, 2)}</span>,
    },
    {
      id: "server_toks",
      header: "Server tok/s",
      align: "right",
      value: (m) => m.server_tok_s,
      cell: (m) => <span className="readout">{num(m.server_tok_s, 1)}</span>,
    },
    {
      id: "itl",
      header: <span title="Gateway-measured inter-token latency, 60 s mean">ITL</span>,
      align: "right",
      value: (m) => m.itl_ms,
      cell: (m) => (
        <span className="readout">{m.itl_ms == null ? "—" : `${num(m.itl_ms)} ms`}</span>
      ),
    },
    {
      id: "server_running",
      header: "Server run / wait",
      align: "right",
      value: (m) => (m.server_running ?? 0) * 1000 + (m.server_waiting ?? 0),
      cell: (m) => (
        <span className="readout">
          {m.server_running == null && m.server_waiting == null
            ? "—"
            : `${num(m.server_running)} / ${num(m.server_waiting)}`}
        </span>
      ),
    },
    {
      id: "kv",
      header: "KV cache",
      align: "right",
      value: (m) => m.kv_cache_pct,
      cell: (m) => (
        <span className="readout">{m.kv_cache_pct == null ? "—" : `${num(m.kv_cache_pct)}%`}</span>
      ),
    },
    {
      id: "prefix",
      header: (
        <span title="Prefix-cache hit ratio over recent traffic — how much prompt recompute the cache is saving">
          Prefix cache
        </span>
      ),
      align: "right",
      value: (m) => m.eff_prefix_hit_pct,
      cell: (m) => (
        <span className="readout">
          {m.eff_prefix_hit_pct == null ? "—" : `${num(m.eff_prefix_hit_pct)}%`}
        </span>
      ),
    },
    {
      id: "spec",
      header: (
        <span title="Speculative-decoding token acceptance ratio over recent traffic — only shown when the engine runs with --speculative-config">
          Spec decode
        </span>
      ),
      align: "right",
      value: (m) => m.eff_spec_accept_pct,
      cell: (m) => (
        <span className="readout">
          {m.eff_spec_accept_pct == null ? "—" : `${num(m.eff_spec_accept_pct)}%`}
        </span>
      ),
    },
    {
      id: "trend",
      header: <span title="Dispatched requests per second, last 60 s">Trend (RPS)</span>,
      cell: (m) => <RpsTrend points={m.rps_trend} />,
    },
  ];
  return (
    <>
      <SortTable<LiveModel>
        caption="Models"
        rows={filteredLiveModels}
        columns={cols}
        rowKey={(m) => `${m.server}/${m.model}`}
        storageKey="obs.sorts.models"
        initialSort={{ id: "status", desc: false }}
        searchText={(m) => `${m.model} ${m.server} ${m.server_type ?? ""}`}
        searchLabel="Filter server or model…"
        query={liveQuery}
        onQueryChange={setLiveQuery}
        toolbar={
          <div className="flex flex-wrap items-center gap-2">
            <Select
              aria-label="Filter by server"
              className="w-40"
              value={activeLiveServer}
              onChange={(e) => setServerFilter(e.target.value)}
            >
              <option value="all">All servers</option>
              {liveServers.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </Select>
            <Select
              aria-label="Filter by status"
              className="w-48"
              value={statusFilter}
              onChange={(e) =>
                setStatusFilter(e.target.value as "all" | "active" | "idle" | "errors")
              }
            >
              <option value="all">All statuses</option>
              <option value="active">Active (running or queued)</option>
              <option value="idle">Idle</option>
              <option value="errors">Errors / server down</option>
            </Select>
            {liveFiltersActive && (
              <button
                type="button"
                className="rounded-control border border-hairline px-3 py-1.5 text-sm text-ink transition-colors hover:bg-inset"
                onClick={() => {
                  setServerFilter("all");
                  setStatusFilter("all");
                  setLiveQuery("");
                }}
              >
                Clear
              </button>
            )}
            <span className="ml-auto text-caption text-ink-muted" aria-live="polite">
              <span className="readout">{filteredLiveModels.length}</span>
              {filteredLiveModels.length !== live.models.length && (
                <>
                  {" "}
                  of <span className="readout">{live.models.length}</span>
                </>
              )}{" "}
              models
            </span>
            {timeframe}
          </div>
        }
        onRowClick={(m) => setPicked({ server: m.server, model: m.model })}
        empty={
          live.models.length > 0 ? (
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
      {picked && (
        <ModelDialog
          server={picked.server}
          model={picked.model}
          row={board.get(`${picked.server}/${picked.model}`)}
          onClose={() => setPicked(null)}
        />
      )}
    </>
  );
}

function ModelDialog({
  server,
  model,
  row,
  onClose,
}: {
  server: string;
  model: string;
  row?: BoardRow;
  onClose: () => void;
}) {
  const [timeframe, setTimeframe] = useState<(typeof TIMEFRAMES)[number]["value"]>("1h");
  const hist = useQuery({
    ...historyQuery(timeframe, server, model),
    refetchInterval: timeframe === "1s" ? 1000 : false,
  });
  const entry: HistoryModel | undefined = hist.data?.models.find(
    (m) => m.model === model && m.server === server,
  );
  // The live view keeps seconds it has already drawn when a poll comes back emptier
  // (another replica answered), so the chart never blanks and redraws.
  const series = useLiveSeries(
    entry?.series,
    timeframe === "1s",
    `${server}/${model}/${timeframe}`,
    ts,
  );
  const totals = useMemo(() => {
    const requests = series.reduce((a, p) => a + p.requests, 0);
    const errors = series.reduce((a, p) => a + p.errors, 0);
    const tokens = series.reduce((a, p) => a + p.tokens, 0);
    const toks = series.map((p) => p.tok_s).filter((v) => v > 0);
    const ttft = series.map((p) => p.ttft_p50_ms).filter((v): v is number => v != null);
    return {
      requests,
      errors,
      tokens,
      peak: series.reduce((a, p) => Math.max(a, p.rps), 0),
      errorPct: requests ? (errors / requests) * 100 : 0,
      avgTok: toks.length ? toks.reduce((a, b) => a + b, 0) / toks.length : null,
      avgTtft: ttft.length ? ttft.reduce((a, b) => a + b, 0) / ttft.length : null,
    };
  }, [series]);

  const reqData = useMemo<AlignedData>(
    () => [
      series.map((p) => ts(p.timestamp)),
      series.map((p) => p.requests),
      series.map((p) => p.errors),
    ],
    [series],
  );
  const ttftData = useMemo<AlignedData>(
    () => [
      series.map((p) => ts(p.timestamp)),
      series.map((p) => p.ttft_p50_ms),
      series.map((p) => p.ttft_p90_ms),
      series.map((p) => p.tok_s),
    ],
    [series],
  );

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      size="xl"
      title={model}
      description={`${server}${row ? ` · ${row.word}` : ""}`}
      footer={
        <Segmented
          label="Timeframe"
          value={timeframe}
          options={TIMEFRAMES}
          onChange={setTimeframe}
        />
      }
    >
      <div className="space-y-4">
        <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Stat label="Peak RPS" value={fmtFixed(totals.peak, 2)} />
          <Stat label="Requests" value={num(totals.requests)} />
          <Stat label="Error rate" value={`${fmtFixed(totals.errorPct, 2)}%`} />
          <Stat label="Tokens" value={num(totals.tokens)} />
          <Stat
            label="Avg tok/s"
            value={totals.avgTok == null ? "—" : fmtFixed(totals.avgTok, 1)}
          />
          <Stat
            label="Avg TTFT p50"
            value={totals.avgTtft == null ? "—" : `${num(totals.avgTtft)} ms`}
          />
          <Stat label="Live tok/s" value={fmtFixed(row?.tokS, 1)} />
          <Stat label="KV cache" value={row?.kv == null ? "—" : `${num(row.kv)}%`} />
        </dl>
        {hist.isError && (
          <p className="text-sm text-down">History could not be loaded. Try another timeframe.</p>
        )}
        {!hist.isLoading && series.length === 0 ? (
          <p className="text-sm text-ink-muted">
            No history for this model in the last {timeframe}.
          </p>
        ) : (
          <div className="grid gap-4 lg:grid-cols-2">
            <div>
              <h3 className="mb-1 text-sm font-semibold text-ink">Requests and errors</h3>
              <UPlotChart
                data={reqData}
                height={200}
                label={`Requests and errors for ${model} over the last ${timeframe}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  axes: [axis(), axis({ size: 48 })],
                  series: [
                    {},
                    {
                      label: "Requests",
                      fill: token("chart-1"),
                      stroke: token("chart-1"),
                      paths: barsPath,
                      points: { show: false },
                    },
                    {
                      label: "Errors",
                      fill: token("down"),
                      stroke: token("down"),
                      paths: barsPath,
                      points: { show: false },
                    },
                  ],
                })}
              />
            </div>
            <div>
              <h3 className="mb-1 text-sm font-semibold text-ink">Time to first token and tok/s</h3>
              <UPlotChart
                data={ttftData}
                height={200}
                label={`TTFT p50, p90 and tokens per second for ${model} over the last ${timeframe}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  scales: {
                    x: { time: true },
                    ms: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] },
                  },
                  axes: [
                    axis(),
                    axis({ size: 48 }),
                    axis({
                      scale: "ms",
                      side: 1,
                      size: 56,
                      grid: { show: false },
                      values: (_u, v) => v.map((n) => `${n} ms`),
                    }),
                  ],
                  series: [
                    {},
                    {
                      label: "TTFT p50",
                      scale: "ms",
                      stroke: token("chart-1"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                    {
                      label: "TTFT p90",
                      scale: "ms",
                      stroke: token("ink-muted"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                    {
                      label: "Tok/s",
                      stroke: token("accent"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                  ],
                })}
              />
            </div>
          </div>
        )}
        <Badge>
          {timeframe === "1s"
            ? `Live: last ${LIVE_WINDOW_S} s, updates every second`
            : "Stored history: loads when the range changes"}
        </Badge>
      </div>
    </Dialog>
  );
}

/** 60-second per-second RPS sparkline (oldest → newest). Zero-series stays flat and dim. */
function RpsTrend({ points }: { points?: number[] | null }) {
  const pts = points?.length ? points : null;
  const max = pts ? Math.max(...pts, 1) : 1;
  const live = pts ? pts.some((p) => p > 0) : false;
  const w = 120;
  const h = 24;
  const path = pts
    ? pts
        .map((p, i) => {
          const x = (i / Math.max(1, pts.length - 1)) * w;
          const y = h - 2 - (p / max) * (h - 4);
          return `${i === 0 ? "M" : "L"}${x.toFixed(1)} ${y.toFixed(1)}`;
        })
        .join("")
    : "";
  const last = pts ? (pts[pts.length - 1] ?? 0) : 0;
  return (
    <div className="flex items-center justify-end gap-1.5" title={`Peak ${max} req/s over 60 s`}>
      {pts ? (
        <svg
          width={w}
          height={h}
          className={live ? "text-accent-fg" : "text-ink-faint"}
          aria-hidden
        >
          <path
            d={path}
            fill="none"
            stroke="currentColor"
            strokeWidth={1.4}
            strokeLinejoin="round"
            vectorEffect="non-scaling-stroke"
          />
          <circle
            cx={w}
            cy={h - 2 - (last / max) * (h - 4)}
            r={1.8}
            fill="currentColor"
            opacity={live ? 1 : 0.35}
          />
        </svg>
      ) : (
        <span className="text-caption text-ink-faint">no traffic</span>
      )}
      {live && <span className="readout text-caption text-ink-muted">{max}</span>}
    </div>
  );
}
