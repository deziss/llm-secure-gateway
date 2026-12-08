import { useQuery } from "@tanstack/react-query";
import { getRouteApi, Link } from "@tanstack/react-router";
import {
  Activity,
  BarChart3,
  Columns2,
  FlaskConical,
  FolderKey,
  MessageSquare,
  Network,
  RefreshCw,
} from "lucide-react";
import { useMemo } from "react";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { Skeleton } from "@/components/ui/skeleton";
import { atLeast, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { fmtNumber } from "@/lib/format";
import {
  LIVE_OPTIONS,
  overviewQuery,
  RANGES,
  type Range,
  spendQuery,
  systemMetricsQuery,
  topModelsQuery,
  trafficQuery,
} from "./api";
import { LiveTrafficChart, SpendChart, TelemetryChart } from "./charts";
import { modelRows, obsLiveQuery, serverRows } from "./fleet";
import { FleetBoard } from "./fleet-board";
import { KpiBand } from "./kpi-band";
import {
  AttentionPanel,
  attentionCount,
  CachePanel,
  EdgePanel,
  MoreLink,
  SecurityPanel,
  ServerHealthPanel,
  TopModelsPanel,
} from "./panels";
import { useLiveMetrics } from "./use-live-metrics";

const route = getRouteApi("/_admin/");

export function DashboardPage() {
  const ctx = useUIContext();
  return atLeast(ctx, "manager") ? <OperationsDashboard /> : <MemberHome />;
}

const timeFmt = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

function OperationsDashboard() {
  const ctx = useUIContext();
  // Observability data is fetched for anyone the server itself lets in (manager+); the board then
  // decides from the data it actually got. The licence cap is never what shows or hides a tab.
  const canFetchObs = atLeast(ctx, "manager");
  const { range, live } = route.useSearch();
  const navigate = route.useNavigate();
  const set = (patch: Partial<{ range: Range; live: number }>) =>
    navigate({ search: (s) => ({ ...s, ...patch }), replace: true });

  const overview = useQuery(overviewQuery(range, live));
  const traffic = useQuery(trafficQuery(range, live));
  const spend = useQuery(spendQuery(live));
  const top = useQuery(topModelsQuery(live));
  const metrics = useQuery(systemMetricsQuery(live));
  const liveFeed = useLiveMetrics();
  const obs = useQuery({ ...obsLiveQuery, enabled: canFetchObs });
  const modelBoardRows = useMemo(() => (obs.data ? modelRows(obs.data) : undefined), [obs.data]);
  const backendRows = useMemo(
    () => (overview.data ? serverRows(overview.data.backends) : undefined),
    [overview.data],
  );
  const hasModelRows = (modelBoardRows?.length ?? 0) > 0;
  const attention =
    (hasModelRows ? modelBoardRows : backendRows)?.filter((r) => r.attention).length ?? 0;
  const serverCount = overview.data?.backends.length ?? 0;

  const failing = overview.isError && overview.data;
  const updated = overview.dataUpdatedAt ? timeFmt.format(overview.dataUpdatedAt) : null;
  const t = traffic.data;

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-ink">Fleet board</h1>
          <p className="mt-1 text-sm text-ink-muted">
            {hasModelRows || backendRows
              ? `${hasModelRows ? `${modelBoardRows?.length ?? 0} models on ` : ""}${serverCount} ${serverCount === 1 ? "server" : "servers"} · ${
                  attention
                    ? `${attention} need${attention === 1 ? "s" : ""} attention`
                    : "all clear"
                }`
              : "Gateway traffic, model health and spend"}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Segmented
            label="Time range"
            value={range}
            options={RANGES.map((r) => ({ value: r, label: r }))}
            onChange={(r) => set({ range: r })}
          />
          <label className="flex items-center gap-2 text-caption text-ink-muted">
            Refresh
            <select
              value={live}
              onChange={(e) => set({ live: Number(e.target.value) })}
              className="h-9 rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
            >
              {LIVE_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            onClick={() => {
              void overview.refetch();
              void traffic.refetch();
            }}
            className="grid size-9 place-items-center rounded-control border border-hairline text-ink-muted hover:bg-inset hover:text-ink"
            aria-label="Refresh now"
          >
            <RefreshCw className={cn("size-4", overview.isFetching && "animate-spin")} />
          </button>
          <p
            className={cn("num text-caption", failing ? "text-warn" : "text-ink-muted")}
            aria-live="polite"
          >
            {failing
              ? "Showing saved data · updates failing"
              : updated
                ? `Updated ${updated}`
                : "Loading…"}
          </p>
        </div>
      </header>

      {overview.isError && !overview.data && (
        <Panel className="border-down/40 p-5 text-sm text-down" role="alert">
          Couldn't load the dashboard: {overview.error.message}. Retrying.
        </Panel>
      )}

      {overview.data && attentionCount(overview.data) > 0 && (
        <AttentionPanel overview={overview.data} />
      )}

      <KpiBand
        range={range}
        overview={overview.data}
        spend={spend.data}
        metrics={metrics.data}
        liveClients={liveFeed.data?.total_active_ips}
      />

      <div className="grid grid-cols-1 items-start gap-4 md:grid-cols-2 xl:grid-cols-12">
        <div className="min-w-0 md:col-span-2 xl:col-span-6">
          <FleetBoard
            modelRows={modelBoardRows}
            serverRows={backendRows}
            loading={canFetchObs && obs.isPending}
            serverLoading={overview.isPending}
          />
        </div>

        <div className="grid min-w-0 grid-cols-1 gap-4 md:col-span-2 xl:col-span-6">
          <Panel>
            <PanelHeader
              icon={<BarChart3 />}
              title={`Inference telemetry · ${range}`}
              description="Requests, errors & p90 TTFT"
              actions={<MoreLink href="/observe/models">Observe</MoreLink>}
            />
            {t && (
              <dl className="grid grid-cols-3 gap-2 border-b border-hairline px-3 py-2 text-caption">
                <div className="min-w-0">
                  <dt className="truncate text-ink-muted">Peak RPS</dt>
                  <dd className="num font-semibold text-ink">{t.peak_rps.toFixed(2)}</dd>
                </div>
                <div className="min-w-0">
                  <dt className="truncate text-ink-muted">p50 TTFT</dt>
                  <dd className="num font-semibold text-ink">
                    {t.ttft_p50_ms == null ? "—" : `${Math.round(t.ttft_p50_ms)} ms`}
                  </dd>
                </div>
                <div className="min-w-0">
                  <dt className="truncate text-ink-muted">Tokens</dt>
                  <dd className="num truncate font-semibold text-ink">
                    {fmtNumber(t.total_tokens)}
                  </dd>
                </div>
              </dl>
            )}
            <div className="px-2 pb-3 pt-1">
              {t ? <TelemetryChart traffic={t} height={175} /> : <Skeleton className="mx-2 h-44" />}
            </div>
          </Panel>

          <Panel>
            <PanelHeader
              icon={<Activity />}
              title="Live traffic · 15 min"
              description="Requests per minute"
              actions={<TransportBadge transport={liveFeed.transport} />}
            />
            <div className="px-2 pb-3 pt-1">
              {liveFeed.data ? (
                <LiveTrafficChart points={liveFeed.data.traffic} height={240} />
              ) : (
                <Skeleton className="mx-2 h-60" />
              )}
            </div>
          </Panel>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <EdgePanel ips={liveFeed.data?.active_ips} />
        <TopModelsPanel models={top.data?.top_models} />
        {/* Without per-model rows the board above already lists servers. */}
        {hasModelRows ? (
          <ServerHealthPanel backends={overview.data?.backends} />
        ) : (
          <SecurityPanel security={overview.data?.security} />
        )}
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <Panel className="xl:col-span-2">
          <PanelHeader
            icon={<BarChart3 />}
            title="Spend · last 14 days"
            description="Token cost across all providers"
            actions={<MoreLink href="/spend">Cost details</MoreLink>}
          />
          <div className="px-3 pb-4">
            {spend.data ? (
              <SpendChart daily={spend.data.daily} />
            ) : (
              <Skeleton className="mx-2 h-48" />
            )}
          </div>
        </Panel>
        <div className="min-w-0 space-y-4">
          {hasModelRows && <SecurityPanel security={overview.data?.security} />}
          <CachePanel cache={overview.data?.cache} />
        </div>
      </div>
    </div>
  );
}

function TransportBadge({
  transport,
}: {
  transport: ReturnType<typeof useLiveMetrics>["transport"];
}) {
  const text = {
    connecting: "Connecting",
    sse: "Live",
    polling: "Polling every 5 s",
    paused: "Paused (tab hidden)",
  }[transport];
  return (
    <span className="inline-flex items-center gap-1.5 text-caption text-ink-muted">
      <span
        aria-hidden
        className={cn(
          "size-2 rounded-full",
          transport === "sse"
            ? "animate-pulse bg-ok"
            : transport === "polling"
              ? "bg-warn"
              : "bg-ink-faint",
        )}
      />
      {text}
    </span>
  );
}

const MEMBER_LINKS = [
  {
    href: "/playground/chat",
    icon: MessageSquare,
    title: "Chat playground",
    text: "Talk to any model the gateway routes, with token and latency readouts.",
  },
  {
    href: "/playground",
    icon: FlaskConical,
    title: "API tester",
    text: "Send raw requests, inspect headers and copy cURL or SDK code.",
  },
  {
    href: "/playground/embed",
    icon: Network,
    title: "Embeddings",
    text: "Embed text and explore it as a map, matrix or search.",
  },
  {
    href: "/playground/compare",
    icon: Columns2,
    title: "Compare models",
    text: "Send one prompt to two models side by side.",
  },
];

/** Developers and viewers: no fleet data, straight to the tools they use. */
function MemberHome() {
  const ctx = useUIContext();
  return (
    <div className="space-y-4">
      <header>
        <h1 className="text-2xl font-semibold tracking-tight">Welcome back</h1>
        <p className="mt-1 text-sm text-ink-muted">Signed in as {ctx.user?.email}</p>
      </header>
      {atLeast(ctx, "developer") && (
        <Panel className="flex flex-wrap items-center justify-between gap-4 p-5">
          <div className="flex items-center gap-3">
            <FolderKey className="size-5 text-accent-fg" aria-hidden />
            <div>
              <h2 className="font-semibold">API keys and projects</h2>
              <p className="text-caption text-ink-muted">
                Issue keys, set model permissions and copy client setup snippets.
              </p>
            </div>
          </div>
          <MoreLink href="/projects">Go to projects</MoreLink>
        </Panel>
      )}
      <ul className="grid gap-4 sm:grid-cols-2">
        {MEMBER_LINKS.map(({ href, icon: Icon, title, text }) => (
          <li key={href}>
            <Link
              to={href}
              className="group flex h-full gap-4 rounded-panel border border-hairline bg-raised p-5 transition-colors hover:border-accent/50"
            >
              <Icon className="size-5 shrink-0 text-accent-fg" aria-hidden />
              <span>
                <span className="block font-semibold group-hover:text-accent-fg">{title}</span>
                <span className="mt-1 block text-sm text-ink-muted">{text}</span>
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}
