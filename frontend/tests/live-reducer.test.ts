import type { ObsModel } from "@/features/dashboard/fleet";
import type { ObsPayload } from "@/features/observability/types";
import {
  applyPatch,
  applySnapshot,
  detectRevisionGap,
  parseRevision,
} from "@/features/observe/live/live-reducer";

const model = (over: Partial<ObsModel> = {}): ObsModel => ({
  server: "srv-1",
  model: "qwen-7b",
  server_type: "vllm",
  rps_60s: 1.5,
  requests_60s: 90,
  errors_60s: 0,
  waiting: 0,
  generating: 1,
  server_waiting: 0,
  server_running: 1,
  tok_s_throughput: 45,
  server_tok_s: 45,
  ttft_p50_ms: 120,
  kv_cache_pct: 32,
  ...over,
});

const payload = (over: Partial<ObsPayload> = {}): ObsPayload => ({
  generated_at: "2026-01-01T00:00:00Z",
  instance: "gw-1",
  replicas: ["gw-1"],
  scope: "replica",
  models: [model()],
  servers: [{ name: "srv-1", server_type: "vllm", status: "ok", error: null, fetched_at: null }],
  groups: [],
  gpus: [],
  nodes: [],
  sinks: [],
  process: { pid: 123, rss_bytes: 1024 },
  ...over,
});

describe("live-reducer", () => {
  it("applies snapshots with structural sharing for unchanged rows and slices", () => {
    const prev = payload({
      models: [model({ model: "m1" }), model({ model: "m2", rps_60s: 2 })],
    });
    const next = applySnapshot(prev, {
      generated_at: "2026-01-01T00:00:05Z",
      models: [model({ model: "m1" }), model({ model: "m2", rps_60s: 4 })],
      servers: [
        { name: "srv-1", server_type: "vllm", status: "ok", error: null, fetched_at: null },
      ],
      process: { pid: 123, rss_bytes: 1024 },
    });

    expect(next.models[0]).toBe(prev.models[0]);
    expect(next.models[1]).not.toBe(prev.models[1]);
    expect(next.models[1]?.rps_60s).toBe(4);
    expect(next.servers).toBe(prev.servers);
    expect(next.process).toBe(prev.process);
  });

  it("preserves omitted topics on partial topic snapshots", () => {
    const prev = payload({
      gpus: [{ name: "gpu-host-1", source: "agent", url: "http://gpu:9400", gpus: [] }],
    });
    const next = applySnapshot(prev, {
      generated_at: "2026-01-01T00:00:05Z",
      models: [model({ rps_60s: 3 })],
    });
    expect(next.gpus).toBe(prev.gpus);
    expect(next.models[0]?.rps_60s).toBe(3);
  });

  it("applies patch upserts and removals with structural sharing", () => {
    const prev = payload({
      models: [model({ model: "m1" }), model({ model: "m2" }), model({ model: "m3" })],
    });

    const patched = applyPatch(prev, {
      generated_at: "2026-01-01T00:00:06Z",
      upsert: {
        models: [
          model({ model: "m1" }), // identical -> keeps identity
          model({ model: "m2", kv_cache_pct: 88 }), // changed
          model({ model: "m4", rps_60s: 9 }), // new
        ],
      },
      remove: {
        models: ["srv-1/m3"],
      },
    });

    expect(patched).toBeDefined();
    expect(patched?.models.map((m) => m.model)).toEqual(["m1", "m2", "m4"]);
    expect(patched?.models[0]).toBe(prev.models[0]);
    expect(patched?.models[1]).not.toBe(prev.models[1]);
    expect(patched?.models[1]?.kv_cache_pct).toBe(88);
    expect(patched?.servers).toBe(prev.servers);
  });

  it("applies LiveHub wire patches envelope with pipe IDs and deployment bags", () => {
    const baseEngine = {
      server: "srv-1",
      server_type: "vllm",
      kind: "vllm",
      status: "ok",
      error: null,
      running: 1,
      waiting: 0,
      kv_cache_pct: 10,
      gen_tok_s: 5,
      ray_apps: null,
      ray_dashboard_error: null,
      ray_metrics_error: null,
      k8s: null,
      fetched_at: null,
    };
    const baseContainer = {
      host: "gpu-1",
      model: "qwen-7b",
      engine: "vllm",
      image: "vllm/vllm-openai",
      image_tag: "latest",
      health: "healthy",
      restart_count: 0,
    };
    const prev = payload({
      models: [model({ model: "m1" }), model({ model: "m2" })],
      deployments: {
        engines: [baseEngine],
        containers: [
          { ...baseContainer, id: "c1", name: "vllm-1", state: "running" },
          { ...baseContainer, id: "c2", name: "vllm-2", state: "exited" },
        ],
        docker_errors: [],
        clusters: [],
      },
    });

    const patched = applyPatch(prev, {
      rev: 12,
      generated_at: "2026-01-01T00:00:08Z",
      patches: {
        models: {
          upsert: [model({ model: "m1", rps_60s: 9 })],
          remove: ["srv-1|m2"],
        },
        deployments: {
          engines: {
            upsert: [{ ...baseEngine, running: 3, waiting: 1, kv_cache_pct: 40, gen_tok_s: 20 }],
            remove: [],
          },
          containers: {
            upsert: [],
            remove: ["gpu-1|c2"],
          },
        },
      },
    });

    expect(patched?.models.map((m) => [m.model, m.rps_60s])).toEqual([["m1", 9]]);
    expect(patched?.deployments?.engines[0]?.running).toBe(3);
    expect(patched?.deployments?.containers.map((c) => c.id)).toEqual(["c1"]);
  });

  it("returns undefined on patch when no prior snapshot exists", () => {
    expect(applyPatch(undefined, { models: [model()] })).toBeUndefined();
  });

  it("parses revisions and detects Last-Event-ID gaps", () => {
    expect(parseRevision("42")).toBe(42);
    expect(parseRevision(7)).toBe(7);
    expect(parseRevision("")).toBeNull();
    expect(parseRevision("abc")).toBeNull();

    expect(detectRevisionGap(null, 1)).toBe(false);
    expect(detectRevisionGap(5, 6)).toBe(false);
    expect(detectRevisionGap(5, 5)).toBe(false);
    expect(detectRevisionGap(5, 7)).toBe(true);
    expect(detectRevisionGap(5, 1)).toBe(true);
  });
});
