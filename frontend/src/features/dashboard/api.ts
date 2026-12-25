import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export const RANGES = ["1h", "24h", "7d", "30d"] as const;
export type Range = (typeof RANGES)[number];

/** Refresh cadences. Every non-off cadence is honoured with a 10 s floor. */
export const LIVE_OPTIONS = [
  { value: 0, label: "Off" },
  { value: 10_000, label: "10s" },
  { value: 30_000, label: "30s" },
  { value: 60_000, label: "1m" },
  { value: 300_000, label: "5m" },
  { value: 900_000, label: "15m" },
] as const;

export interface Headline {
  range: Range;
  requests: number;
  errors: number;
  error_rate: number;
  tokens: number;
  avg_rps: number;
  requests_delta_pct: number | null;
  tokens_delta_pct: number | null;
  ttft_p50_ms: number | null;
  ttft_p90_ms: number | null;
  avg_ttft_ms: number | null;
}

export interface BudgetAlert {
  kind: "owner" | "key";
  label: string;
  owner_id: string;
  spent_usd: number;
  budget_usd: number;
  ratio: number;
}

export interface Overview {
  generated_at: string;
  uptime_seconds: number;
  range: Range;
  headline: Headline;
  month_cost_usd: number;
  alerts: {
    budgets: BudgetAlert[];
    expiring_keys: { label: string; owner_id: string; expires_at: string }[];
  };
  cache: { entries: number; hits: number; tokens_saved: number };
  security: {
    audit_enabled: boolean;
    denied_24h: number;
    errors_24h: number;
    recent: {
      timestamp: string;
      event_type: string;
      identity: string | null;
      resource: string | null;
      decision: string;
    }[];
  };
  backends: {
    name: string;
    backend_type: string;
    models: number;
    state: "closed" | "open" | "half_open" | "idle" | (string & {});
    avg_latency_ms: number | null;
  }[];
}

export interface SpendTotals {
  cost_usd: number;
  input_tokens: number;
  output_tokens: number;
  requests: number;
}

export interface Spend {
  today: SpendTotals;
  yesterday: SpendTotals;
  month: SpendTotals;
  prev_month_to_date: SpendTotals;
  daily: { date: string; cost_usd: number; requests: number }[];
}

export interface TopModel {
  model: string;
  requests: number;
  tokens: number;
  cost_usd: number;
}

export interface TrafficBucket {
  timestamp: string;
  granularity: "minute" | "hour" | "day";
  requests: number;
  tokens: number;
  errors: number;
  avg_ttft_ms: number | null;
  ttft_p50_ms: number | null;
  ttft_p90_ms: number | null;
}

export interface Traffic {
  range: Range;
  granularity: "minute" | "hour" | "day";
  total_requests: number;
  total_tokens: number;
  total_errors: number;
  error_rate: number;
  avg_rps: number;
  peak_rps: number;
  ttft_p50_ms: number | null;
  ttft_p90_ms: number | null;
  hourly: TrafficBucket[];
}

export interface ActiveIp {
  ip: string;
  ip_display: string;
  real_ip: string | null;
  last_seen_seconds_ago: number;
  user_agent: string | null;
  client_tool: string | null;
  request_count: number;
  models: string[];
  /** True when the IP also/only accessed a host model port directly, bypassing the gateway. */
  direct?: boolean;
}

export interface LiveTrafficPoint {
  /** Start of the minute bucket in epoch seconds; the axis renders it in the viewer's zone. */
  minute: number;
  /** Same minute as "HH:MM" in UTC — a fallback for readers without a local formatter. */
  label: string;
  count: number;
}

export interface LiveMetrics {
  active_ips: ActiveIp[];
  total_active_ips: number;
  traffic: LiveTrafficPoint[];
}

export interface SystemMetrics extends LiveMetrics {
  total_backends: number;
  total_users: number;
  active_backends?: number;
  total_models_available?: number;
  system?: { cpu_percent: number; memory_percent: number };
}

const every = (ms: number, floor: number) => (ms === 0 ? false : Math.max(ms, floor));

export const overviewQuery = (range: Range, live: number) =>
  queryOptions({
    queryKey: ["dashboard", "overview", range],
    queryFn: () => api<Overview>(`/admin/dashboard/overview?range=${range}`),
    refetchInterval: every(live, 10_000),
  });

export const trafficQuery = (range: Range, live: number) =>
  queryOptions({
    queryKey: ["dashboard", "traffic", range],
    queryFn: () => api<Traffic>(`/admin/dashboard/traffic-24h?range=${range}`),
    refetchInterval: every(live, 10_000),
  });

export const spendQuery = (live: number) =>
  queryOptions({
    queryKey: ["dashboard", "spend"],
    queryFn: () => api<Spend>("/admin/dashboard/spend"),
    staleTime: 10_000,
    refetchInterval: every(live, 10_000),
  });

export const topModelsQuery = (live: number) =>
  queryOptions({
    queryKey: ["dashboard", "top-models"],
    queryFn: () => api<{ top_models: TopModel[] }>("/admin/dashboard/top-models"),
    staleTime: 10_000,
    refetchInterval: every(live, 10_000),
  });

export const systemMetricsQuery = (live: number) =>
  queryOptions({
    queryKey: ["admin", "metrics"],
    queryFn: () => api<SystemMetrics>("/admin/metrics"),
    refetchInterval: every(live, 10_000),
  });
