import { fmtBytes, fmtMiB, fmtUptime } from "@/features/observability/fmt";
import {
  containerHealth,
  engineHealth,
  filterIntegrations,
  integrationState,
  legacyObservabilityTarget,
  resolveTab,
  sortIncidents,
  traceBucket,
  traceFilter,
  visibleTabs,
} from "@/features/observability/logic";
import type { Incident, Integration, Trace } from "@/features/observability/types";
import type { UIContext } from "@/features/session/api";

const ctx = (role: string, caps: Record<string, boolean> = {}): UIContext => ({
  version: "t",
  user: { id: "1", email: "a@b.c", role, is_superuser: false },
  caps,
  tier: "community",
  registration: false,
  remember_days: 0,
  allow_insecure_http: false,
  scope_options: [],
});

test("alert center is admin-only and capability gated", () => {
  expect(visibleTabs(ctx("manager"))).not.toContain("alerts");
  expect(visibleTabs(ctx("admin"))).toContain("alerts");
  expect(visibleTabs(ctx("admin", { alert_center: false }))).not.toContain("alerts");
  expect(visibleTabs(ctx("developer"))).toEqual([]);
});

test("unknown or hidden tabs fall back to the first visible one", () => {
  const visible = visibleTabs(ctx("manager"));
  expect(resolveTab("alerts", visible)).toBe("models");
  expect(resolveTab("traces", visible)).toBe("traces");
});

test("engine and container health words", () => {
  expect(engineHealth("ok")).toBe("ok");
  expect(engineHealth("unreachable")).toBe("down");
  expect(engineHealth("unsupported")).toBe("idle");
  expect(containerHealth({ state: "running", health: "unhealthy" })).toBe("down");
  expect(containerHealth({ state: "exited", health: null })).toBe("idle");
});

const trace = (over: Partial<Trace>): Trace => ({
  request_id: "r1",
  timestamp: "2026-01-01T00:00:00Z",
  owner_id: "u1",
  model: "qwen",
  provider: "vllm",
  status_code: 200,
  duration_ms: 10,
  ttft_ms: 5,
  input_tokens: 1,
  output_tokens: 1,
  total_tokens: 2,
  cost_usd: 0,
  cache_hit: false,
  error_type: null,
  phases: {},
  ...over,
});

test("trace buckets and filters", () => {
  expect(traceBucket(trace({ status_code: 429 }))).toBe("throttled");
  expect(traceBucket(trace({ status_code: 502 }))).toBe("server");
  expect(traceBucket(trace({ status_code: 403 }))).toBe("blocked");
  expect(traceBucket(trace({ status_code: 200 }))).toBe("ok");
  const list = [
    trace({ request_id: "a", cache_hit: true }),
    trace({ request_id: "b", status_code: 429 }),
  ];
  expect(
    traceFilter(list, { q: "", status: "all", cache: "hit" }).map((t) => t.request_id),
  ).toEqual(["a"]);
  expect(
    traceFilter(list, { q: "B", status: "throttled", cache: "all" }).map((t) => t.request_id),
  ).toEqual(["b"]);
});

const integ = (over: Partial<Integration>): Integration => ({
  name: "x",
  builtin: false,
  title: "X",
  description: "d",
  signals: ["traces"],
  enabled: true,
  configured: true,
  ...over,
});

test("integration states and filter", () => {
  expect(integrationState(integ({}))).toBe("active");
  expect(integrationState(integ({ enabled: false }))).toBe("off");
  expect(integrationState(integ({ error: "boom" }))).toBe("failing");
  expect(integrationState(integ({ configured: false, env_configured: false }))).toBe(
    "not-configured",
  );
  const list = [
    integ({ name: "a", title: "Alpha" }),
    integ({ name: "b", title: "Beta", enabled: false }),
  ];
  expect(filterIntegrations(list, { q: "alp", state: "all" }).map((i) => i.name)).toEqual(["a"]);
  expect(filterIntegrations(list, { q: "", state: "off" }).map((i) => i.name)).toEqual(["b"]);
});

test("incidents sort critical first, newest first within a severity", () => {
  const inc = (id: number, severity: string, started_at: string): Incident => ({
    id,
    rule_id: null,
    rule_name: "r",
    metric: "m",
    target: null,
    severity,
    state: "firing",
    started_at,
    resolved_at: null,
    ack_by: null,
    ack_at: null,
    summary: null,
    detail: {},
    value: null,
  });
  const sorted = sortIncidents([
    inc(1, "warning", "2026-01-01T00:00:00Z"),
    inc(2, "critical", "2026-01-01T00:00:00Z"),
    inc(3, "critical", "2026-01-02T00:00:00Z"),
  ]);
  expect(sorted.map((i) => i.id)).toEqual([3, 2, 1]);
});

test("byte and uptime formatting", () => {
  expect(fmtBytes(null)).toBe("—");
  expect(fmtBytes(1536)).toBe("1.5 KiB");
  expect(fmtMiB(1024)).toBe("1.0 GiB");
  expect(fmtUptime(90_000)).toBe("1d 1h");
  expect(fmtUptime(3_700)).toBe("1h 1m");
});

test("query strings skip empty values", async () => {
  const { qs } = await import("@/features/observability/api");
  expect(qs({ timeframe: "1h", server: "", model: undefined, limit: 5 })).toBe(
    "?timeframe=1h&limit=5",
  );
  expect(qs({ agent: "" })).toBe("");
});

test("agents tab is visible to managers, alerts only to admins", () => {
  const visible = visibleTabs(ctx("manager"));
  expect(visible).toContain("agents");
  expect(visible).not.toContain("alerts");
  expect(visibleTabs(ctx("admin"))).toContain("alerts");
});

test("legacy /observability?tab=x redirects to split Observe and Data sources routes", () => {
  expect(legacyObservabilityTarget("models")).toEqual({ to: "/observe/models" });
  expect(legacyObservabilityTarget("groups")).toEqual({
    to: "/observe/models",
    search: { view: "groups" },
  });
  expect(legacyObservabilityTarget("gpus")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "gpus" },
  });
  expect(legacyObservabilityTarget("hardware")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "gpus" },
  });
  expect(legacyObservabilityTarget("nodes")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "nodes" },
  });
  expect(legacyObservabilityTarget("deployments")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "deployments" },
  });
  expect(legacyObservabilityTarget("gateway")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "gateway" },
  });
  expect(legacyObservabilityTarget("traces")).toEqual({
    to: "/observe/traces",
    search: { tab: "live" },
  });
  expect(legacyObservabilityTarget("agents")).toEqual({
    to: "/observe/traces",
    search: { tab: "agents" },
  });
  expect(legacyObservabilityTarget("alerts")).toEqual({
    to: "/observe/alerts",
    search: { tab: "incidents" },
  });
  expect(legacyObservabilityTarget("integrations")).toEqual({
    to: "/data-sources",
    search: { tab: "integrations" },
  });
  expect(legacyObservabilityTarget("port-access")).toEqual({
    to: "/observe/infrastructure",
    search: { tab: "port-access" },
  });
  expect(legacyObservabilityTarget(undefined)).toEqual({ to: "/observe/models" });
});
