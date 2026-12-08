import type { Health } from "@/components/ui/status";
import { atLeast, hasCap, type UIContext } from "@/features/session/api";
import type { Incident, Integration, Trace } from "./types";

export const OBS_TABS = [
  { value: "models", label: "Models" },
  { value: "groups", label: "Groups" },
  { value: "gpus", label: "GPUs" },
  { value: "infrastructure", label: "Infrastructure" },
  { value: "deployments", label: "Deployments" },
  { value: "gateway", label: "Gateway" },
  { value: "traces", label: "Live traces" },
  { value: "integrations", label: "Integrations" },
  { value: "agents", label: "Agent intelligence" },
  { value: "alerts", label: "Alert Center" },
  { value: "port-access", label: "Port access" },
] as const;

export type ObsTab = (typeof OBS_TABS)[number]["value"];

export const TAB_VALUES = OBS_TABS.map((t) => t.value) as ObsTab[];

/** Tabs this user may see. Alert Center is admin-only on the server; port access and the rest need manager. */
export function visibleTabs(ctx: UIContext): ObsTab[] {
  return OBS_TABS.filter((t) => {
    if (t.value === "alerts") return ctx.user?.role === "admin" && hasCap(ctx, "alert_center");
    if (t.value === "agents") return atLeast(ctx, "manager");
    return atLeast(ctx, "manager");
  }).map((t) => t.value);
}

/** Pick the requested tab if the user can see it, else the first visible tab. */
export function resolveTab(requested: ObsTab, visible: ObsTab[]): ObsTab {
  return visible.includes(requested) ? requested : (visible[0] ?? "models");
}

/** Status word for a model-server engine status string. */
export function engineHealth(status: string | null | undefined): Health {
  switch (status) {
    case "ok":
      return "ok";
    case "unreachable":
    case "backoff":
    case "error":
      return "down";
    case "unsupported":
    case "skipped":
    case "disabled":
      return "idle";
    case undefined:
    case null:
      return "unknown";
    default:
      return "warn";
  }
}

/** Container health word: unhealthy, restarting or OOM-killed reads as down. */
export function containerHealth(c: {
  state: string | null;
  health: string | null;
  oom_killed?: boolean;
}): Health {
  if (c.health === "unhealthy" || c.state === "restarting" || c.oom_killed) return "down";
  if (c.state === "running") return "ok";
  if (c.state === "exited" || c.state === "dead") return "idle";
  return "unknown";
}

export function workloadHealth(status: string): Health {
  if (status === "down" || status === "unreachable") return "down";
  if (status === "degraded") return "warn";
  if (status === "ok" || status === "healthy" || status === "ready") return "ok";
  if (status === "disabled") return "idle";
  return "unknown";
}

export function traceFilter(
  traces: Trace[],
  f: {
    q: string;
    status: "all" | "ok" | "throttled" | "server" | "blocked" | "error";
    cache: "all" | "hit" | "miss";
  },
): Trace[] {
  const needle = f.q.trim().toLowerCase();
  return traces.filter((t) => {
    if (
      needle &&
      !`${t.request_id} ${t.model} ${t.provider ?? ""} ${t.owner_id ?? ""}`
        .toLowerCase()
        .includes(needle)
    )
      return false;
    if (f.status !== "all" && traceBucket(t) !== f.status) return false;
    if (f.cache === "hit" && !t.cache_hit) return false;
    if (f.cache === "miss" && t.cache_hit) return false;
    return true;
  });
}

/** Status buckets used by the trace filter. */
export function traceBucket(t: Trace): "ok" | "throttled" | "server" | "blocked" | "error" {
  if (t.status_code === 429) return "throttled";
  if (t.status_code >= 500) return "server";
  if (t.status_code === 403 || t.error_type === "blocked") return "blocked";
  if (t.status_code >= 400 || t.error_type) return "error";
  return "ok";
}

export function integrationState(i: Integration): "active" | "failing" | "off" | "not-configured" {
  if (!i.configured && !i.env_configured && i.builtin !== true) return "not-configured";
  if (i.status === "error" || i.error) return "failing";
  if (!i.enabled) return "off";
  return "active";
}

export function filterIntegrations(
  list: Integration[],
  f: { q: string; state: string },
): Integration[] {
  const needle = f.q.trim().toLowerCase();
  return list.filter((i) => {
    if (needle && !`${i.title} ${i.name} ${i.description}`.toLowerCase().includes(needle))
      return false;
    if (f.state !== "all" && integrationState(i) !== f.state) return false;
    return true;
  });
}

export function sortIncidents(list: Incident[]): Incident[] {
  const rank: Record<string, number> = { critical: 0, warning: 1, info: 2 };
  return [...list].sort(
    (a, b) =>
      (rank[a.severity] ?? 3) - (rank[b.severity] ?? 3) ||
      (b.started_at ?? "").localeCompare(a.started_at ?? ""),
  );
}

export function severityHealth(sev: string): Health {
  return sev === "critical" ? "down" : sev === "warning" ? "warn" : "idle";
}

/** Model-level filter for the Models tab: status buckets from the live payload. */
export function modelStatusBucket(m: {
  requests_60s: number;
  errors_60s: number;
  server_running: number | null;
  generating: number | null;
}) {
  if (m.errors_60s > 0 && m.requests_60s > 0 && m.errors_60s / m.requests_60s >= 0.05)
    return "errors";
  if (m.requests_60s > 0 || (m.server_running ?? 0) > 0 || (m.generating ?? 0) > 0) return "active";
  return "idle";
}
