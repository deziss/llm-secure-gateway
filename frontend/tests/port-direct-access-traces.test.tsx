import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { ConfirmProvider } from "@/components/ui/confirm";
import type { UIContext } from "@/features/session/api";

const mockCtx: UIContext = {
  version: "3.0.0",
  user: { id: "u1", email: "admin@deziss.com", role: "admin", is_superuser: true },
  caps: { observability: true, observability_live: true },
  tier: "enterprise",
  registration: false,
  remember_days: 7,
  allow_insecure_http: false,
  scope_options: [],
};

const mockNav = vi.fn();

const mockPortReport = {
  severity: "unexplained_hits",
  explanation: "Checking ports",
  totals: {
    ports_watched: 1,
    ports_listening: 1,
    hits: 4,
    hits_unexplained: 4,
    routed_requests: 0,
    direct_traces: 2,
  },
  hosts: [],
  deployed_servers: [],
  unattributed_gpu_load: [],
  traces: [
    {
      trace_id: "t-unexp",
      timestamp: "2026-12-24T12:00:00Z",
      event_type: "direct_port_hit",
      host: "Neysa160",
      port: 13313,
      server: "160",
      models: ["qwen3.8-flash-next"],
      peer_ip: "10.7.10.99",
      verdict: "unexplained",
      explained: false,
      hits_delta: 4,
      total_hits: 4,
      active_connections: 2,
      recent_time_wait: 1,
      worker_pids: [],
      detail: "10.7.10.99 -> Neysa160:13313 · +4 hits (total 4)",
    },
    {
      trace_id: "t-local",
      timestamp: "2026-12-24T11:59:00Z",
      event_type: "active_socket",
      host: "Neysa159",
      port: 8002,
      server: "Kokoro159",
      models: ["kokoro"],
      peer_ip: "127.0.0.1",
      verdict: "local",
      explained: true,
      hits_delta: 0,
      total_hits: 1,
      active_connections: 1,
      recent_time_wait: 0,
      worker_pids: [],
      detail: "127.0.0.1 -> Neysa159:8002 · 1 ESTABLISHED",
    },
  ],
};

vi.mock("@tanstack/react-router", () => ({
  getRouteApi: () => ({
    useSearch: () => ({ tab: "port-access", range: "1h" }),
    useNavigate: () => mockNav,
  }),
  createFileRoute: () => () => ({}),
  redirect: () => new Error("redirect"),
}));

vi.mock("@/features/session/api", async () => {
  const actual =
    await vi.importActual<typeof import("@/features/session/api")>("@/features/session/api");
  return {
    ...actual,
    useUIContext: () => mockCtx,
  };
});

vi.mock("@/features/observe/live/use-live-topic", () => ({
  useLiveTopic: () => ({
    data: {
      scope: "cluster",
      instance: "gw-1",
      gpus: [],
      nodes: [],
      deployments: { engines: [], containers: [], clusters: [] },
      process: {},
      models: [],
      servers: [],
    },
    ageSeconds: 1,
    mode: "sse",
    isError: false,
  }),
  LiveStatusBadge: () => <span data-testid="live-badge" />,
}));

vi.mock("@/lib/api", () => ({
  api: vi.fn(async (url: string) => {
    if (url.startsWith("/admin/observability/port-access")) return mockPortReport;
    if (url.startsWith("/admin/servers")) return [];
    return {};
  }),
}));

import { DataSourcesPage } from "@/features/data-sources/data-sources-page";
import { InfrastructurePage } from "@/features/observe/infrastructure/infrastructure-page";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={qc}>
      <ConfirmProvider>{children}</ConfirmProvider>
    </QueryClientProvider>
  );
}

describe("Port direct access traces placement & trace rendering", () => {
  it("renders Port direct access traces inside Infrastructure and displays recorded traces", async () => {
    render(<InfrastructurePage />, { wrapper });

    expect(screen.getByRole("tab", { name: /Port direct access traces/i })).toBeInTheDocument();
    expect(
      await screen.findByRole("heading", { name: "Recorded direct port access traces" }),
    ).toBeInTheDocument();
    expect(await screen.findByText("10.7.10.99")).toBeInTheDocument();
    expect(screen.getByText("127.0.0.1")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /All direct traces/i }));
    expect(screen.getByRole("button", { name: /Unexplained only/i })).toBeInTheDocument();
    expect(screen.getByText("10.7.10.99")).toBeInTheDocument();
    expect(screen.queryByText("127.0.0.1")).not.toBeInTheDocument();
  });

  it("removes Port access tab from DataSourcesPage", () => {
    render(<DataSourcesPage />, { wrapper });
    expect(screen.queryByRole("tab", { name: /Port access/i })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /GPU hosts/i })).toBeInTheDocument();
  });
});
