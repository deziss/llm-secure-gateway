import { queryOptions } from "@tanstack/react-query";
import type { FlapTone } from "@/components/ui/flap";
import { api } from "@/lib/api";
import type { Overview } from "./api";

/** Subset of GET /admin/observability/live used by the fleet board. */
export interface ObsModel {
  server: string;
  model: string;
  server_type: string | null;
  rps_60s: number;
  requests_60s: number;
  errors_60s: number;
  waiting: number | null;
  generating: number | null;
  server_waiting: number | null;
  server_running: number | null;
  tok_s_throughput: number | null;
  server_rps?: number | null;
  server_tok_s: number | null;
  ttft_p50_ms: number | null;
  kv_cache_pct: number | null;
  gateway_traffic?: boolean;
  rps_10s?: number | null;
  tok_s_throughput_live?: number | null;
  delta_s_avg?: number | null;
  delta_s_live?: number | null;
  /** Last 60 one-second dispatched-request counts, oldest first. */
  rps_trend?: number[] | null;
  server_status?: string | null;
}

export interface ObsServer {
  name: string;
  server_type: string;
  status: "ok" | "unreachable" | "unsupported" | "backoff" | "skipped" | (string & {});
  error: string | null;
  fetched_at: string | null;
}

/** Where a model runs, from the deployments block of the live payload. */
export interface ObsContainer {
  id?: string;
  host: string;
  name: string;
  model: string | null;
  engine: string | null;
  image: string | null;
  image_tag: string | null;
  state: string | null;
  health: string | null;
  restart_count: number | null;
  oom_killed?: boolean;
  exit_code?: number | null;
  compose_project?: string | null;
  compose_service?: string | null;
  gpus?: unknown;
}

export interface ObsWorkload {
  name: string;
  namespace?: string | null;
  status: string;
  replicas_desired: number | null;
  replicas_ready: number | null;
  restarts: number | null;
  image: string | null;
  image_tag: string | null;
  nodes: string[];
  problems?: string[];
}

export interface ObsCluster {
  name: string;
  api_url: string | null;
  enabled: boolean;
  status: string;
  error: string | null;
  namespaces: string[];
  fetched_at: string | null;
  workloads: ObsWorkload[];
}

export interface ObsEngine {
  server: string;
  server_type: string | null;
  kind: string | null;
  status: string | null;
  error: string | null;
  running: number | null;
  waiting: number | null;
  kv_cache_pct: number | null;
  gen_tok_s: number | null;
  ray_apps: unknown[] | null;
  ray_dashboard_error: string | null;
  ray_metrics_error: string | null;
  k8s: { cluster: string; namespace: string; name: string; status: string } | null;
  fetched_at: string | null;
}

export interface ObsHostModel {
  host: string;
  model: string;
  engine: string;
  server: string | null;
  replicas: number;
  vram_used_mib: number | null;
  gpu_total_mib: number | null;
  gpus: string[];
}

export interface ObsDeployments {
  engines: ObsEngine[];
  containers: ObsContainer[];
  docker_errors: { host: string; error: string }[];
  clusters: ObsCluster[];
  host_models?: ObsHostModel[];
}

export interface ObsLive {
  generated_at: string;
  models: ObsModel[];
  servers: ObsServer[];
  deployments?: ObsDeployments;
}

export type Platform = "docker" | "kubernetes";

/** Platforms a model is deployed on: Docker when a container serves it, Kubernetes when its server is linked to a cluster workload. */
export function platformsFor(m: ObsModel, d?: ObsDeployments): Platform[] {
  if (!d) return [];
  const out: Platform[] = [];
  if (d.containers.some((c) => c.model === m.model)) out.push("docker");
  if (d.engines.some((e) => e.server === m.server && e.k8s)) out.push("kubernetes");
  return out;
}

export const obsLiveQuery = queryOptions({
  queryKey: ["observability", "live", "fleet"],
  queryFn: () => api<ObsLive>("/admin/observability/live?topics=models,servers,deployments"),
  refetchInterval: 5_000,
});

export interface BoardRow {
  key: string;
  name: string;
  detail: string;
  word: string;
  tone: FlapTone;
  attention: boolean;
  serving: boolean;
  ttft: number | null;
  kv: number | null;
  queue: number | null;
  tokS: number | null;
  latency: number | null;
  platforms: Platform[];
}

const KV_SLOW = 90;
const QUEUE_SLOW = 10;
const ERR_RATE = 0.05;

/** Status words, worst first. Thresholds: KV ≥ 90 % or queue ≥ 10 reads SLOW; ≥ 5 % errors reads ERR. */
export function modelStatus(m: ObsModel, srv?: ObsServer): { word: string; tone: FlapTone } {
  if (srv?.status === "unreachable" || srv?.status === "backoff")
    return { word: "DOWN", tone: "down" };
  if (m.requests_60s > 0 && m.errors_60s / m.requests_60s >= ERR_RATE)
    return { word: "ERR", tone: "down" };
  const queue = m.server_waiting ?? m.waiting ?? 0;
  if ((m.kv_cache_pct ?? 0) >= KV_SLOW || queue >= QUEUE_SLOW)
    return { word: "SLOW", tone: "warn" };
  const busy = m.requests_60s > 0 || (m.server_running ?? 0) > 0 || (m.generating ?? 0) > 0;
  return busy ? { word: "OK", tone: "ok" } : { word: "IDLE", tone: "idle" };
}

const RANK: Record<FlapTone, number> = { down: 0, warn: 1, ok: 2, idle: 3 };
const byWorst = (a: BoardRow, b: BoardRow) =>
  RANK[a.tone] - RANK[b.tone] || a.name.localeCompare(b.name);

/** Pick the best live tok/s figure: positive engine rate, else gateway live (10 s), else 60 s. */
export function pickLiveTokS(m: {
  server_tok_s?: number | null;
  tok_s_throughput_live?: number | null;
  tok_s_throughput?: number | null;
}): number | null {
  if (m.server_tok_s != null && m.server_tok_s > 0) return m.server_tok_s;
  if (m.tok_s_throughput_live != null && m.tok_s_throughput_live > 0)
    return m.tok_s_throughput_live;
  if (m.tok_s_throughput != null && m.tok_s_throughput > 0) return m.tok_s_throughput;
  return m.server_tok_s ?? m.tok_s_throughput_live ?? m.tok_s_throughput ?? null;
}

export function modelRows(live: ObsLive): BoardRow[] {
  const servers = new Map(live.servers.map((s) => [s.name, s]));
  return live.models
    .map((m) => {
      const st = modelStatus(m, servers.get(m.server));
      return {
        key: `${m.server}/${m.model}`,
        name: m.model,
        detail: `${m.server_type ?? "server"} · ${m.server}`,
        ...st,
        attention: st.tone === "down" || st.tone === "warn",
        serving: st.tone !== "idle",
        ttft: m.ttft_p50_ms,
        kv: m.kv_cache_pct,
        queue: m.server_waiting ?? m.waiting,
        tokS: pickLiveTokS(m),
        latency: null,
        platforms: platformsFor(m, live.deployments),
      };
    })
    .sort(byWorst);
}

const CIRCUIT: Record<string, { word: string; tone: FlapTone }> = {
  open: { word: "DOWN", tone: "down" },
  half_open: { word: "RETRY", tone: "warn" },
  closed: { word: "OK", tone: "ok" },
  idle: { word: "IDLE", tone: "idle" },
};

/** Without the observability licence: one row per server from circuit-breaker state. */
export function serverRows(backends: Overview["backends"]): BoardRow[] {
  return backends
    .map((b) => {
      const st = CIRCUIT[b.state] ?? { word: "?", tone: "idle" as FlapTone };
      return {
        key: b.name,
        name: b.name,
        detail: `${b.backend_type} · ${b.models} ${b.models === 1 ? "model" : "models"}`,
        ...st,
        attention: st.tone === "down" || st.tone === "warn",
        serving: st.tone === "ok",
        ttft: null,
        kv: null,
        queue: null,
        tokS: null,
        latency: b.avg_latency_ms,
        platforms: [],
      };
    })
    .sort(byWorst);
}

/** Remembers when each row's word last changed, across reloads in this tab. */
export function trackChanges(rows: BoardRow[], now = Date.now()): Map<string, number | null> {
  const KEY = "fleet.changes";
  let seen: Record<string, { word: string; at: number | null }> = {};
  try {
    seen = JSON.parse(sessionStorage.getItem(KEY) ?? "{}");
  } catch {
    /* corrupt entry: start over */
  }
  const out = new Map<string, number | null>();
  for (const r of rows) {
    const prev = seen[r.key];
    if (!prev) seen[r.key] = { word: r.word, at: null };
    else if (prev.word !== r.word) seen[r.key] = { word: r.word, at: now };
    out.set(r.key, seen[r.key]?.at ?? null);
  }
  try {
    sessionStorage.setItem(KEY, JSON.stringify(seen));
  } catch {
    /* storage full or blocked: ages still work for this render */
  }
  return out;
}

/** One Ray Serve replica as the dashboard reports it. */
export interface RayReplica {
  id: string;
  state: string | null;
  node_ip: string | null;
  pid: number | null;
}

interface RayDeployment {
  name: string;
  status?: string | null;
  replicas_healthy?: number | null;
  replicas_target?: number | null;
  replica_states?: Record<string, number>;
  replicas?: RayReplica[];
}

/** Replica totals across every Ray Serve deployment of one engine; null when none reported. */
export function rayReplicaSummary(
  e: Pick<ObsEngine, "ray_apps"> | undefined,
): { running: number; target: number | null; states: Record<string, number> } | null {
  const apps = (e?.ray_apps ?? []) as { deployments?: RayDeployment[] }[];
  let running = 0;
  let target: number | null = null;
  let seen = false;
  const states: Record<string, number> = {};
  for (const app of apps) {
    for (const d of app.deployments ?? []) {
      if (d.replicas_healthy == null && d.replicas_target == null && !d.replica_states) continue;
      seen = true;
      running += d.replicas_healthy ?? 0;
      if (d.replicas_target != null) target = (target ?? 0) + d.replicas_target;
      for (const [k, v] of Object.entries(d.replica_states ?? {})) states[k] = (states[k] ?? 0) + v;
    }
  }
  return seen ? { running, target, states } : null;
}
