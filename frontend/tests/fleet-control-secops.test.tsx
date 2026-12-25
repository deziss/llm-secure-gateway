import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ConfirmProvider } from "@/components/ui/confirm";

const apiMock = vi.fn();

vi.mock("@/lib/api", () => ({
  api: (...args: unknown[]) => apiMock(...args),
}));

vi.mock("@/features/session/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/session/api")>();
  return {
    ...actual,
    useUIContext: () => ({
      version: "3.0.0",
      user: { id: "u1", email: "admin@example.com", role: "admin", is_superuser: true },
      caps: { observability: false, observability_live: true },
      tier: "community",
      registration: false,
      remember_days: 7,
      allow_insecure_http: false,
      scope_options: [],
    }),
  };
});

import { SecOpsPanel } from "@/features/audit/secops-panel";
import { FleetControlTab } from "@/features/observe/fleet-control/fleet-control-tab";

function wrap(ui: ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return (
    <QueryClientProvider client={qc}>
      <ConfirmProvider>{ui}</ConfirmProvider>
    </QueryClientProvider>
  );
}

describe("FleetControlTab", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders KPIs, recommendations, model matrix, GPU inventory, and unconfigured Conman state", async () => {
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/observability/fleet-control") {
        return Promise.resolve({
          generated_at: "2026-12-24T12:00:00Z",
          summary: {
            hosts: 1,
            gpus_total: 2,
            vram_total_gib: 160,
            vram_used_gib: 80,
            vram_free_gib: 80,
            servers_total: 2,
            servers_healthy: 1,
            models_total: 1,
            models_saturated: 1,
            active_quarantines: 1,
            open_circuits: 1,
            total_tok_s: 142.5,
            total_waiting: 6,
            total_running: 4,
          },
          gpu_hosts: [
            {
              name: "gpu-host-1",
              status: "ok",
              source: "agent",
              error: null,
              gpu_count: 1,
              vram_used_gib: 80,
              vram_total_gib: 160,
              vram_headroom_pct: 50,
              avg_util_pct: 78,
              gpus: [
                {
                  index: 0,
                  name: "NVIDIA H100",
                  vendor: "nvidia",
                  uuid: "gpu-0",
                  util_pct: 78,
                  memory_used_mb: 40960,
                  memory_total_mb: 81920,
                  temp_c: 68,
                  power_w: 310,
                  xid_errors: 0,
                  ecc_dbe: 0,
                },
              ],
            },
          ],
          process_allocations: [],
          models: [
            {
              model: "qwen2.5-72b",
              servers: [
                {
                  name: "vllm-a",
                  server_type: "vllm",
                  status: "ok",
                  circuit_state: "open",
                  quarantined: true,
                  kv_cache_pct: 91.2,
                  running: 4,
                  waiting: 6,
                  tok_s: 142.5,
                  rps: 1.8,
                },
              ],
              replicas: 2,
              healthy_replicas: 1,
              degraded_replicas: 1,
              kv_cache_pct: 91.2,
              waiting: 6,
              running: 4,
              queue_depth: 10,
              ttft_p50_ms: 120.4,
              ttft_p95_ms: 280.0,
              tok_s: 142.5,
              tps: 35.0,
              rps: 1.8,
              vram_allocated_mb: 40960,
              quarantined: true,
              quarantine_reason: "429 burst on vllm-a",
              quarantine_remaining_s: 45,
              k8s_ready_replicas: 1,
              k8s_desired_replicas: 2,
              estimated_max_concurrent_agents: 8,
              headroom_pct: 4.4,
              capacity_status: "saturated",
            },
          ],
          servers: [],
          recommendations: [
            {
              severity: "critical",
              code: "kv_cache_saturated",
              target: "qwen2.5-72b",
              message: "KV cache usage is 91.2% on qwen2.5-72b (threshold 88%).",
              action: "Enable prefix_aware spill routing.",
            },
          ],
        });
      }
      if (path === "/admin/conman/fleet") {
        return Promise.resolve({
          configured: false,
          agents: [],
          scopes: [],
          replica_groups: [],
        });
      }
      return Promise.resolve({});
    });

    render(wrap(<FleetControlTab />));

    expect((await screen.findAllByText("qwen2.5-72b")).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/KV cache usage is 91\.2%/)).toBeInTheDocument();
    expect(screen.getByText(/Enable prefix_aware spill routing/)).toBeInTheDocument();
    expect(screen.getByText("gpu-host-1")).toBeInTheDocument();
    expect(screen.getByText("Unconfigured")).toBeInTheDocument();
    expect(screen.getByText(/429 burst on vllm-a/)).toBeInTheDocument();
  });

  it("supports Conman host containers and admin actions when configured", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/observability/fleet-control") {
        return Promise.resolve({
          generated_at: "2026-12-24T12:00:00Z",
          summary: {
            hosts: 0,
            gpus_total: 0,
            vram_total_gib: 0,
            vram_used_gib: 0,
            vram_free_gib: 0,
            servers_total: 0,
            servers_healthy: 0,
            models_total: 0,
            models_saturated: 0,
            active_quarantines: 0,
            open_circuits: 0,
            total_tok_s: 0,
            total_waiting: 0,
            total_running: 0,
          },
          gpu_hosts: [],
          process_allocations: [],
          models: [],
          servers: [],
          recommendations: [],
        });
      }
      if (path === "/admin/conman/fleet") {
        return Promise.resolve({
          configured: true,
          agents: [{ id: "agent-1", name: "node-a", status: "online" }],
          scopes: [{ key: "prod/vllm", namespace: "llm", workload: "vllm-qwen", status: "ready" }],
          replica_groups: [],
        });
      }
      if (path === "/admin/conman/agents/agent-1/containers") {
        return Promise.resolve({
          agent_id: "agent-1",
          containers: [{ id: "c1", name: "vllm-worker", state: "running" }],
        });
      }
      return Promise.resolve({ ok: true });
    });

    render(wrap(<FleetControlTab />));

    expect(await screen.findByText("Connected")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Containers" }));
    expect(await screen.findByText("vllm-worker")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Restart vllm-worker" }));
    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith(
        "/admin/conman/agents/agent-1/containers/c1/restart",
        expect.objectContaining({ method: "POST" }),
      );
    });
  });
});

describe("SecOpsPanel", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders SecOps KPIs, incident table, chronological timeline, and status transitions", async () => {
    const user = userEvent.setup();
    const incident = {
      incident_id: "sec-abc123",
      title: "OWASP-LLM01: prompt_injection, guardrail_block",
      category: "OWASP-LLM01",
      categories: ["OWASP-LLM01"],
      severity: "high" as const,
      status: "open" as const,
      owner_id: "team-alpha",
      correlation_key: "team-alpha:identity:alice",
      identity: "alice",
      run_id: "run-9",
      ip_address: "10.0.0.5",
      event_count: 2,
      timeline: [
        {
          timestamp: "2026-12-24T12:01:00Z",
          ts: 1798113660,
          event_type: "guardrail_block",
          category: "OWASP-LLM01",
          severity: "high",
          identity: "alice",
          owner_id: "team-alpha",
          run_id: "run-9",
          resource: "model:qwen",
          decision: "deny",
          ip_address: "10.0.0.5",
          metadata: {},
        },
        {
          timestamp: "2026-12-24T12:00:00Z",
          ts: 1798113600,
          event_type: "prompt_injection",
          category: "OWASP-LLM01",
          severity: "medium",
          identity: "alice",
          owner_id: "team-alpha",
          run_id: "run-9",
          resource: "model:qwen",
          decision: "deny",
          ip_address: "10.0.0.5",
          metadata: {},
        },
      ],
      created_at: "2026-12-24T12:00:00Z",
      updated_at: "2026-12-24T12:01:00Z",
      acknowledged_by: null,
      acknowledged_at: null,
      resolved_by: null,
      resolved_at: null,
      notes: [],
      notification_count: 1,
    };

    apiMock.mockImplementation((path: string) => {
      if (path.startsWith("/admin/secops/summary")) {
        return Promise.resolve({
          window_hours: 24,
          generated_at: "2026-12-24T12:05:00Z",
          total_incidents: 1,
          open_incidents: 1,
          pending_staged: 0,
          by_status: { open: 1, acknowledged: 0, resolved: 0, false_positive: 0 },
          by_severity: { low: 0, medium: 0, high: 1, critical: 0 },
          by_category: { "OWASP-LLM01": 1 },
          notifications_sent: 1,
          notifications_suppressed: 0,
        });
      }
      if (path.startsWith("/admin/secops/incidents?")) {
        return Promise.resolve({ total: 1, limit: 100, offset: 0, incidents: [incident] });
      }
      if (path === "/admin/secops/incidents/sec-abc123") {
        return Promise.resolve(incident);
      }
      return Promise.resolve({ ...incident, status: "acknowledged" });
    });

    render(wrap(<SecOpsPanel />));

    expect(
      await screen.findByText("OWASP-LLM01: prompt_injection, guardrail_block"),
    ).toBeInTheDocument();
    expect(await screen.findByText("Chronological events (2)")).toBeInTheDocument();

    const items = screen.getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("prompt_injection");
    expect(items[1]).toHaveTextContent("guardrail_block");

    await user.type(screen.getByLabelText("Incident resolution note"), "Verified benign test");
    await user.click(screen.getByRole("button", { name: "Acknowledge" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith(
        "/admin/secops/incidents/sec-abc123",
        expect.objectContaining({
          method: "PATCH",
          body: { status: "acknowledged", note: "Verified benign test" },
        }),
      );
    });
  });
});
