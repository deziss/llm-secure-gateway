import { queryOptions } from "@tanstack/react-query";
import { useMemo, useRef } from "react";
import { api } from "@/lib/api";
import type {
  AgentCompare,
  AgentInsights,
  AgentRun,
  AgentRunDetail,
  AgentRunTimeline,
  AgentSummary,
  AlertRule,
  AlertSummary,
  Com0Config,
  GpuHistory,
  GpuHostRow,
  History,
  InboxFeed,
  Incident,
  IntegrationsResponse,
  K8sCluster,
  NodeHostRow,
  ObsPayload,
  PortReport,
  Trace,
} from "./types";

/** Live payload: the same query key as the dashboard fleet board, so both share one cache entry. */
export { obsLiveQuery } from "@/features/dashboard/fleet";

/** Export-sink status only (Data sources › Integrations). */
export const obsSinksQuery = queryOptions({
  queryKey: ["observability", "live", "sinks"],
  queryFn: () => api<Partial<ObsPayload>>("/admin/observability/live?topics=sinks"),
  refetchInterval: 10_000,
});

/** Query string from the defined, non-empty values only. */
export function qs(o: Record<string, string | number | boolean | null | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o))
    if (v !== undefined && v !== null && v !== "") p.set(k, String(v));
  const s = p.toString();
  return s ? `?${s}` : "";
}

export const historyQuery = (timeframe: string, server?: string, model?: string) =>
  queryOptions({
    queryKey: ["observability", "history", timeframe, server ?? "", model ?? ""],
    queryFn: () => api<History>(`/admin/observability/history${qs({ timeframe, server, model })}`),
    // Stored history is read once per range; it is not polled. The live 1s view sets its own
    // 1 s refetch at the call site.
    staleTime: 30_000,
    refetchInterval: false,
  });

/** Seconds of per-second data the live graphs keep on screen. Older points are dropped from
 *  the chart only; the metrics stay in the database for the stored ranges. */
export const LIVE_WINDOW_S = 30;

/** Keep the last LIVE_WINDOW_S seconds of a per-second series, anchored on its newest point
 *  so a client/server clock skew cannot empty the chart. */
export function trimLiveWindow<T extends { timestamp: string }>(
  series: T[],
  toSeconds: (iso: string) => number,
): T[] {
  if (series.length === 0) return series;
  const newest = Math.max(...series.map((p) => toSeconds(p.timestamp)));
  const cutoff = newest - LIVE_WINDOW_S;
  return series.filter((p) => toSeconds(p.timestamp) > cutoff);
}

/** Fields of a per-second point that only grow while a second is open: a later poll that
 *  reports less for a second already drawn (another replica answered) keeps the larger value.
 *  The per-second gauge/latency fields are excluded: they keep their last non-null value. */
const LIVE_MAX_FIELDS = [
  "requests",
  "errors",
  "tokens",
  "deltas",
  "rps",
  "tok_s",
  "delta_s",
] as const;

/** Merge a fresh per-second window into what is already on screen.
 *
 *  Several gateway replicas each hold only the requests they served. When a poll lands on a
 *  replica that did not see them (no Redis to share the window, or a proxy that does not keep
 *  the browser on one replica), the reply carries zeros and blanks for seconds already drawn.
 *  Keeping the seen seconds stops the chart from emptying and redrawing: counts keep their
 *  maximum, latencies and gauges keep the last non-null value. Seconds only in the new reply
 *  are added; the window is then trimmed to LIVE_WINDOW_S around the newest point. */
export function mergeLiveWindow<T extends { timestamp: string }>(
  prev: readonly T[],
  next: readonly T[],
  toSeconds: (iso: string) => number,
): T[] {
  const byTs = new Map<number, T>();
  for (const p of prev) byTs.set(toSeconds(p.timestamp), p);
  for (const p of next) {
    const key = toSeconds(p.timestamp);
    const old = byTs.get(key);
    if (!old) {
      byTs.set(key, p);
      continue;
    }
    const merged: Record<string, unknown> = { ...old };
    for (const [k, v] of Object.entries(p)) {
      const before = (old as Record<string, unknown>)[k];
      if ((LIVE_MAX_FIELDS as readonly string[]).includes(k)) {
        merged[k] = Math.max(Number(before ?? 0), Number(v ?? 0));
      } else if (v != null) {
        merged[k] = v;
      }
    }
    byTs.set(key, merged as T);
  }
  const out = [...byTs.entries()].sort((a, b) => a[0] - b[0]).map(([, p]) => p);
  return trimLiveWindow(out, toSeconds);
}

/** The live 1s series for one chart, merged across polls (see mergeLiveWindow). Resets when
 *  the series identity (server, model, timeframe) changes. */
export function useLiveSeries<T extends { timestamp: string }>(
  incoming: readonly T[] | undefined,
  active: boolean,
  identity: string,
  toSeconds: (iso: string) => number,
): T[] {
  const kept = useRef<{ id: string; points: T[] }>({ id: identity, points: [] });
  return useMemo(() => {
    const all = incoming ?? [];
    if (!active) return [...all];
    if (kept.current.id !== identity) kept.current = { id: identity, points: [] };
    // The merge is idempotent, so a double invocation on the same input (strict mode)
    // cannot inflate counts.
    const points = mergeLiveWindow(kept.current.points, all, toSeconds);
    kept.current.points = points;
    return points;
  }, [incoming, active, identity, toSeconds]);
}

export const gpuHistoryQuery = (timeframe: string) =>
  queryOptions({
    queryKey: ["observability", "gpu-history", timeframe],
    queryFn: () => api<GpuHistory>(`/admin/observability/gpu-history${qs({ timeframe })}`),
    staleTime: 30_000,
    refetchInterval: 30_000,
    retry: false,
  });

export const tracesQuery = queryOptions({
  queryKey: ["observability", "traces"],
  queryFn: () => api<Trace[]>("/admin/observability/traces?limit=100"),
  refetchInterval: 3_000,
});

export const integrationsQuery = queryOptions({
  queryKey: ["observability", "integrations"],
  queryFn: () => api<IntegrationsResponse>("/admin/observability/integrations"),
  refetchInterval: 30_000,
});

export const portAccessQuery = queryOptions({
  queryKey: ["observability", "port-access"],
  queryFn: () => api<PortReport>("/admin/observability/port-access"),
  staleTime: 30_000,
});

export const gpuHostsQuery = queryOptions({
  queryKey: ["observability", "gpu-hosts"],
  queryFn: () => api<GpuHostRow[]>("/admin/observability/gpu-hosts"),
});

export const nodeHostsQuery = queryOptions({
  queryKey: ["observability", "node-hosts"],
  queryFn: () => api<NodeHostRow[]>("/admin/observability/node-hosts"),
});

export const k8sClustersQuery = queryOptions({
  queryKey: ["observability", "k8s-clusters"],
  queryFn: () => api<K8sCluster[]>("/admin/observability/k8s-clusters"),
});

export const groupsQuery = queryOptions({
  queryKey: ["observability", "groups"],
  queryFn: () => api<{ overrides: Record<string, string[]> }>("/admin/observability/groups"),
});

export const alertSummaryQuery = queryOptions({
  queryKey: ["alerts", "summary"],
  queryFn: () => api<AlertSummary>("/admin/alerts/summary"),
  refetchInterval: 30_000,
});

export const incidentsQuery = (state: "firing" | "resolved") =>
  queryOptions({
    queryKey: ["alerts", "incidents", state],
    queryFn: () =>
      api<{ incidents: Incident[] }>(`/admin/alerts/incidents${qs({ state, limit: 100 })}`).then(
        (r) => r.incidents,
      ),
    refetchInterval: 30_000,
  });

export const alertRulesQuery = queryOptions({
  queryKey: ["alerts", "rules"],
  queryFn: () => api<{ rules: AlertRule[] }>("/admin/alerts/rules").then((r) => r.rules),
  staleTime: 60_000,
});

export const alertMetricsQuery = queryOptions({
  queryKey: ["alerts", "metrics"],
  queryFn: () =>
    api<{
      metrics: { metric: string; target_kind: string; unit: string; description: string }[];
      comparators: string[];
      severities: string[];
    }>("/admin/alerts/metrics"),
  staleTime: 300_000,
});

export const com0Query = queryOptions({
  queryKey: ["notifications", "com0"],
  queryFn: () => api<Com0Config>("/admin/notifications/com0"),
});

export const inboxQuery = queryOptions({
  queryKey: ["notifications", "inbox"],
  queryFn: () => api<InboxFeed>("/admin/notifications/inbox?limit=25"),
  refetchInterval: 60_000,
});

export interface AgentTraceHealth {
  queue_depth: number;
  max_queue: number;
  active_runs: number;
  steps_dropped: number;
  steps_flushed_total: number;
  flush_errors: number;
  last_flush_at: string | null;
  last_flush_count: number;
  fallback_keys_enabled: boolean;
  fallback_window_min: number;
  obs_mode: string;
}

export const agentTraceHealthQuery = queryOptions({
  queryKey: ["observability", "agents", "health"],
  queryFn: () => api<AgentTraceHealth>("/admin/observability/agents/health"),
  refetchInterval: 15_000,
  retry: false,
});

export const agentSummaryQuery = (hours: number) =>
  queryOptions({
    queryKey: ["observability", "agents", "summary", hours],
    queryFn: () => api<AgentSummary>(`/admin/observability/agents/summary${qs({ hours })}`),
    refetchInterval: 15_000,
  });

export const agentInsightsQuery = (hours: number) =>
  queryOptions({
    queryKey: ["observability", "agents", "insights", hours],
    queryFn: () => api<AgentInsights>(`/admin/observability/agent-insights${qs({ hours })}`),
    refetchInterval: 30_000,
  });

export const agentRunsQuery = (agent: string, status: string) =>
  queryOptions({
    queryKey: ["observability", "agents", "runs", agent, status],
    queryFn: () =>
      api<{ runs: AgentRun[] }>(
        `/admin/observability/agent-runs${qs({ limit: 50, agent, status })}`,
      ).then((r) => r.runs),
    refetchInterval: 15_000,
  });

export const agentRunQuery = (id: string) =>
  queryOptions({
    queryKey: ["observability", "agents", "run", id],
    queryFn: () => api<AgentRunDetail>(`/admin/observability/agent-runs/${encodeURIComponent(id)}`),
  });

export const agentRunTimelineQuery = (runId: string) =>
  queryOptions({
    queryKey: ["observability", "agents", "timeline", runId],
    queryFn: () =>
      api<AgentRunTimeline>(
        `/admin/observability/agent-runs/${encodeURIComponent(runId)}/timeline`,
      ),
  });

export const agentCompareQuery = (id: string) =>
  queryOptions({
    queryKey: ["observability", "agents", "compare", id],
    queryFn: () =>
      api<AgentCompare>(`/admin/observability/agent-runs/${encodeURIComponent(id)}/compare`),
  });
