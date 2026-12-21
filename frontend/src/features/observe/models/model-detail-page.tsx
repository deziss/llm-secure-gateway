import { useQuery } from "@tanstack/react-query";
import { getRouteApi, Link } from "@tanstack/react-router";
import { ArrowLeft } from "lucide-react";
import { useMemo } from "react";
import type { AlignedData } from "uplot";
import { axis, barsPath, smoothPath, token, UPlotChart } from "@/components/chart/uplot-chart";
import { Flap } from "@/components/ui/flap";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { modelRows } from "@/features/dashboard/fleet";
import { historyQuery, LIVE_WINDOW_S, useLiveSeries } from "@/features/observability/api";
import { fmtFixed } from "@/features/observability/fmt";
import { LockedPanel } from "@/features/observability/locked";
import { effectiveRange, LockedInline, ProRangePicker } from "@/features/observability/pro-gate";
import type { HistoryModel } from "@/features/observability/types";
import { LiveStatusBadge, useLiveTopic } from "@/features/observe/live/use-live-topic";
import { obsMode, useUIContext } from "@/features/session/api";
import { fmtNumber, parseUtc } from "@/lib/format";

const route = getRouteApi("/_admin/observe/models/$server/$model");

const TIMEFRAMES = [
  { value: "1s", label: "1s" },
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "24h", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
] as const;

/** "1s" is a rolling per-second view, so copy should not read "the last 1s". */
const timeframeSpan = (tf: string) => (tf === "1s" ? `${LIVE_WINDOW_S} s (per second)` : tf);

const ts = (iso: string) => (parseUtc(iso)?.getTime() ?? 0) / 1000;
const num = (v: number | null | undefined, digits = 0) =>
  v == null || !Number.isFinite(v)
    ? "—"
    : v.toLocaleString(undefined, { maximumFractionDigits: digits });

export function ModelDetailPage() {
  const ctx = useUIContext();
  const mode = obsMode(ctx);
  const enabled = mode !== "off";
  const params = route.useParams();
  const server = decodeURIComponent(params.server);
  const model = decodeURIComponent(params.model);
  const { timeframe: requestedTimeframe } = route.useSearch();
  // A live-only plan reads the in-memory 1s window; a longer range in the URL falls back to it.
  const timeframe = effectiveRange(mode, requestedTimeframe);
  const timeframeLabel = timeframeSpan(timeframe);
  const navigate = route.useNavigate();

  const live = useLiveTopic(
    mode === "full" ? ["models", "servers", "deployments"] : ["models", "servers"],
    { enabled },
  );
  const hist = useQuery({
    ...historyQuery(timeframe, server, model),
    enabled,
    refetchInterval: timeframe === "1s" ? 1000 : false,
  });

  const row = useMemo(() => {
    if (!live.data) return undefined;
    return modelRows(live.data).find((r) => r.key === `${server}/${model}`);
  }, [live.data, server, model]);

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

  const liveTokS = useMemo(() => {
    if (row?.tokS != null && row.tokS > 0) return row.tokS;
    if (timeframe === "1s" && entry) {
      if (entry.tok_s_throughput_live != null && entry.tok_s_throughput_live > 0)
        return entry.tok_s_throughput_live;
      if (entry.tok_s_throughput != null && entry.tok_s_throughput > 0)
        return entry.tok_s_throughput;
    }
    return row?.tokS ?? null;
  }, [row?.tokS, timeframe, entry]);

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

  const ttftData = useMemo<AlignedData>(
    () => [
      series.map((p) => ts(p.timestamp)),
      series.map((p) => p.ttft_avg_ms ?? null),
      series.map((p) => p.ttft_p50_ms),
      series.map((p) => p.ttft_p90_ms),
    ],
    [series],
  );
  const itlData = useMemo<AlignedData>(
    () => [series.map((p) => ts(p.timestamp)), series.map((p) => p.itl_ms)],
    [series],
  );
  const kvData = useMemo<AlignedData>(
    () => [series.map((p) => ts(p.timestamp)), series.map((p) => p.kv_cache_pct)],
    [series],
  );
  const queueData = useMemo<AlignedData>(
    () => [
      series.map((p) => ts(p.timestamp)),
      series.map((p) => p.server_waiting),
      series.map((p) => p.server_running),
    ],
    [series],
  );
  // A gauge the engine never reports is null on every point. Draw a note in its
  // panel instead of an empty flat chart. The 1s live window carries no gauge
  // fields at all, so it is never treated as "not reported".
  const kvReported = timeframe === "1s" || series.some((p) => p.kv_cache_pct != null);
  const queueReported =
    timeframe === "1s" || series.some((p) => p.server_waiting != null || p.server_running != null);
  const tokData = useMemo<AlignedData>(
    () => [series.map((p) => ts(p.timestamp)), series.map((p) => p.tok_s)],
    [series],
  );
  const reqData = useMemo<AlignedData>(
    () => [
      series.map((p) => ts(p.timestamp)),
      series.map((p) => p.requests),
      series.map((p) => p.errors),
    ],
    [series],
  );

  if (!enabled) {
    return (
      <Page>
        <PageHeader title={model} description={server} />
        <LockedPanel tier={ctx.tier} />
      </Page>
    );
  }

  return (
    <Page>
      <div>
        <Link
          to="/observe/models"
          className="inline-flex items-center gap-1.5 text-caption font-medium text-ink-muted hover:text-ink"
        >
          <ArrowLeft className="size-3.5" aria-hidden />
          Back to Models
        </Link>
      </div>

      <PageHeader
        title={<span className="readout">{model}</span>}
        description={row ? row.detail : `Server ${server}`}
        actions={
          <>
            {row && <Flap word={row.word} status={row.tone} label={`Status ${row.word}`} />}
            <LiveStatusBadge ageSeconds={live.ageSeconds} mode={live.mode} />
            <ProRangePicker
              label="Timeframe"
              value={timeframe}
              options={TIMEFRAMES}
              mode={mode}
              onChange={(tf) => void navigate({ search: { timeframe: tf }, replace: true })}
            />
          </>
        }
      />

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-3 lg:grid-cols-6">
        <Stat
          label={`Requests (${timeframe === "1s" ? `${LIVE_WINDOW_S} s` : timeframe})`}
          value={fmtNumber(totals.requests)}
        />
        <Stat label="Error rate" value={`${fmtFixed(totals.errorPct, 2)}%`} />
        <Stat label="Peak RPS" value={fmtFixed(totals.peak, 2)} />
        <Stat label="Live TTFT p50" value={row?.ttft == null ? "—" : `${num(row.ttft)} ms`} />
        <Stat label="Live KV cache" value={row?.kv == null ? "—" : `${num(row.kv)}%`} />
        <Stat
          label="Live tok/s"
          value={liveTokS == null ? "—" : fmtFixed(liveTokS, 1)}
          sub={row?.queue != null ? `queue ${num(row.queue)}` : undefined}
        />
      </dl>

      {mode !== "full" && (
        <LockedInline title={`History beyond the last ${LIVE_WINDOW_S} seconds`}>
          Longer ranges are stored history and need the Pro plan.
        </LockedInline>
      )}

      {hist.isError && (
        <p className="text-sm text-down">History could not be loaded. Try another timeframe.</p>
      )}

      {hist.isLoading ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <Skeleton className="h-64" />
          <Skeleton className="h-64" />
          <Skeleton className="h-64" />
          <Skeleton className="h-64" />
        </div>
      ) : series.length === 0 ? (
        <EmptyState title={`No history in the last ${timeframeLabel}`}>
          Try a longer window or wait for requests to be recorded for {model} on {server}.
        </EmptyState>
      ) : (
        <div className="grid gap-4 lg:grid-cols-2">
          <Panel>
            <PanelHeader
              title="Time to first token (TTFT)"
              description="Average, p50 and p90 milliseconds."
            />
            <div className="p-4">
              <UPlotChart
                data={ttftData}
                height={220}
                label={`TTFT avg, p50 and p90 for ${model} over the last ${timeframeLabel}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  scales: {
                    x: { time: true },
                    y: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] },
                  },
                  axes: [axis(), axis({ size: 56, values: (_u, v) => v.map((n) => `${n} ms`) })],
                  series: [
                    {},
                    {
                      label: "Avg",
                      stroke: token("chart-4"),
                      width: 1.5,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                    {
                      label: "p50",
                      stroke: token("chart-1"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                    {
                      label: "p90",
                      stroke: token("ink-muted"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                  ],
                })}
              />
            </div>
          </Panel>

          <Panel>
            <PanelHeader
              title="Inter-token latency (ITL)"
              description="Average decode time per generated token (ms)."
            />
            <div className="p-4">
              <UPlotChart
                data={itlData}
                height={220}
                label={`Inter-token latency for ${model} over the last ${timeframeLabel}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  scales: {
                    x: { time: true },
                    y: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] },
                  },
                  axes: [axis(), axis({ size: 56, values: (_u, v) => v.map((n) => `${n} ms`) })],
                  series: [
                    {},
                    {
                      label: "ITL ms",
                      stroke: token("chart-3"),
                      width: 2,
                      paths: smoothPath,
                      points: { show: false },
                      spanGaps: true,
                    },
                  ],
                })}
              />
            </div>
          </Panel>

          <Panel>
            <PanelHeader
              title="KV cache utilisation"
              description="Engine KV cache occupancy (%)."
            />
            {kvReported ? (
              <div className="p-4">
                <UPlotChart
                  data={kvData}
                  height={220}
                  label={`KV cache percentage for ${model} over the last ${timeframeLabel}`}
                  build={() => ({
                    legend: { show: true, live: true },
                    cursor: { points: { show: false } },
                    scales: { x: { time: true }, y: { range: [0, 100] } },
                    axes: [axis(), axis({ size: 48, values: (_u, v) => v.map((n) => `${n}%`) })],
                    series: [
                      {},
                      {
                        label: "KV cache %",
                        stroke: token("chart-1"),
                        fill: `color-mix(in oklab, ${token("chart-1")} 16%, transparent)`,
                        width: 2,
                        paths: smoothPath,
                        points: { show: false },
                        spanGaps: true,
                      },
                    ],
                  })}
                />
              </div>
            ) : (
              <p className="p-4 text-sm text-ink-muted">
                {entry?.metric_notes?.kv_cache_pct ?? "This server reports no KV-cache metric"}
              </p>
            )}
          </Panel>

          <Panel>
            <PanelHeader
              title="Queue depth"
              description="Waiting and running requests reported by the inference engine."
            />
            {queueReported ? (
              <div className="p-4">
                <UPlotChart
                  data={queueData}
                  height={220}
                  label={`Waiting and running queue depth for ${model} over the last ${timeframeLabel}`}
                  build={() => ({
                    legend: { show: true, live: true },
                    cursor: { points: { show: false } },
                    scales: {
                      x: { time: true },
                      y: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] },
                    },
                    axes: [axis(), axis({ size: 48 })],
                    series: [
                      {},
                      {
                        label: "Waiting",
                        stroke: token("warn"),
                        width: 2,
                        paths: smoothPath,
                        points: { show: false },
                        spanGaps: true,
                      },
                      {
                        label: "Running",
                        stroke: token("chart-3"),
                        width: 2,
                        paths: smoothPath,
                        points: { show: false },
                        spanGaps: true,
                      },
                    ],
                  })}
                />
              </div>
            ) : (
              <p className="p-4 text-sm text-ink-muted">
                {entry?.metric_notes?.server_waiting ??
                  "This server reports no queue depth or running count"}
              </p>
            )}
          </Panel>

          <Panel>
            <PanelHeader title="Throughput (Tok/s)" description="Generated tokens per second." />
            <div className="p-4">
              <UPlotChart
                data={tokData}
                height={220}
                label={`Tokens per second for ${model} over the last ${timeframeLabel}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  scales: {
                    x: { time: true },
                    y: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] },
                  },
                  axes: [axis(), axis({ size: 52 })],
                  series: [
                    {},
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
          </Panel>

          <Panel>
            <PanelHeader title="Requests & errors" description="Volume per bucket." />
            <div className="p-4">
              <UPlotChart
                data={reqData}
                height={220}
                label={`Requests and errors for ${model} over the last ${timeframeLabel}`}
                build={() => ({
                  legend: { show: true, live: true },
                  cursor: { points: { show: false } },
                  scales: { x: { time: true } },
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
          </Panel>
        </div>
      )}

      <Badge>
        {timeframe === "1s"
          ? `Live: last ${LIVE_WINDOW_S} s, updates every second`
          : "Stored history: loads when the range changes"}
      </Badge>
    </Page>
  );
}
