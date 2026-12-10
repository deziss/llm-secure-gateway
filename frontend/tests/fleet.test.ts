import { render, screen } from "@testing-library/react";
import { createElement } from "react";
import { modelRows, modelStatus, type ObsModel, serverRows } from "@/features/dashboard/fleet";
import { FleetBoard } from "@/features/dashboard/fleet-board";

const base: ObsModel = {
  server: "gpu-1",
  model: "m",
  server_type: "vllm",
  rps_60s: 0,
  requests_60s: 0,
  errors_60s: 0,
  waiting: 0,
  generating: 0,
  server_waiting: null,
  server_running: null,
  tok_s_throughput: null,
  server_tok_s: null,
  ttft_p50_ms: null,
  kv_cache_pct: null,
};

test("status words follow the documented thresholds", () => {
  expect(modelStatus(base).word).toBe("IDLE");
  expect(modelStatus({ ...base, requests_60s: 10 }).word).toBe("OK");
  expect(modelStatus({ ...base, requests_60s: 10, kv_cache_pct: 92 }).word).toBe("SLOW");
  expect(modelStatus({ ...base, server_waiting: 12 }).word).toBe("SLOW");
  expect(modelStatus({ ...base, requests_60s: 20, errors_60s: 1 }).word).toBe("ERR");
  expect(
    modelStatus(base, {
      name: "gpu-1",
      server_type: "vllm",
      status: "unreachable",
      error: "x",
      fetched_at: null,
    }).word,
  ).toBe("DOWN");
});

test("rows sort worst first", () => {
  const rows = modelRows({
    generated_at: "",
    servers: [],
    models: [
      { ...base, model: "a", requests_60s: 5 },
      { ...base, model: "b", kv_cache_pct: 95 },
      { ...base, model: "c" },
    ],
  });
  expect(rows.map((r) => r.word)).toEqual(["SLOW", "OK", "IDLE"]);
});

test("server fallback maps circuit-breaker states", () => {
  const rows = serverRows([
    { name: "x", backend_type: "ollama", models: 1, state: "closed", avg_latency_ms: 10 },
    { name: "y", backend_type: "vllm", models: 2, state: "open", avg_latency_ms: null },
  ]);
  expect(rows.map((r) => [r.name, r.word])).toEqual([
    ["y", "DOWN"],
    ["x", "OK"],
  ]);
});

test("platform rows come from the deployments block", () => {
  const live = {
    generated_at: "",
    servers: [],
    models: [
      { ...base, server: "gpu-1", model: "a", requests_60s: 3 },
      { ...base, server: "k8s-1", model: "b" },
      { ...base, server: "gpu-2", model: "c" },
    ],
    deployments: {
      engines: [
        {
          server: "k8s-1",
          server_type: "vllm",
          kind: "vllm",
          status: "ok",
          error: null,
          running: 0,
          waiting: 0,
          kv_cache_pct: null,
          gen_tok_s: null,
          ray_apps: null,
          ray_dashboard_error: null,
          ray_metrics_error: null,
          k8s: { cluster: "c1", namespace: "ml", name: "w", status: "ok" },
          fetched_at: null,
        },
      ],
      containers: [
        {
          host: "h1",
          name: "vllm-a",
          model: "a",
          engine: "vllm",
          image: null,
          image_tag: null,
          state: "running",
          health: null,
          restart_count: 0,
        },
      ],
      docker_errors: [],
      clusters: [],
    },
  };
  const rows = modelRows(live);
  const byName = Object.fromEntries(rows.map((r) => [r.name, r.platforms]));
  expect(byName).toEqual({ a: ["docker"], b: ["kubernetes"], c: [] });
});

test("server fallback rows have no platforms", () => {
  const rows = serverRows([
    { name: "x", backend_type: "ollama", models: 1, state: "closed", avg_latency_ms: 1 },
  ]);
  expect(rows[0]?.platforms).toEqual([]);
});

test("FleetBoard always renders Models and Servers tabs when server rows exist", () => {
  const sRows = serverRows([
    { name: "159", backend_type: "vllm", models: 10, state: "idle", avg_latency_ms: null },
  ]);
  render(
    createElement(FleetBoard, {
      modelRows: undefined,
      serverRows: sRows,
      loading: false,
      serverLoading: false,
    }),
  );
  expect(screen.getByRole("tab", { name: "Models" })).toBeTruthy();
  expect(screen.getByRole("tab", { name: "Servers" })).toBeTruthy();
});

describe("rayReplicaSummary", () => {
  it("sums replicas across Ray Serve deployments", async () => {
    const { rayReplicaSummary } = await import("@/features/dashboard/fleet");
    const e = {
      ray_apps: [
        {
          deployments: [
            {
              name: "A",
              replicas_healthy: 2,
              replicas_target: 3,
              replica_states: { RUNNING: 2, STARTING: 1 },
            },
            { name: "B", replicas_healthy: 1, replicas_target: 1, replica_states: { RUNNING: 1 } },
          ],
        },
      ],
    };
    expect(rayReplicaSummary(e)).toEqual({
      running: 3,
      target: 4,
      states: { RUNNING: 3, STARTING: 1 },
    });
  });

  it("returns null without replica data", async () => {
    const { rayReplicaSummary } = await import("@/features/dashboard/fleet");
    expect(rayReplicaSummary(undefined)).toBeNull();
    expect(rayReplicaSummary({ ray_apps: [{ deployments: [{ name: "x" }] }] })).toBeNull();
  });
});
