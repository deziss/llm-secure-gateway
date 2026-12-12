import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";

const chartCalls: Array<{ label: string; data: unknown[] }> = [];

vi.mock("@tanstack/react-router", () => ({
  getRouteApi: () => ({
    useSearch: () => ({ tab: "gpus", range: "1h" }),
    useNavigate: () => vi.fn(),
  }),
}));

vi.mock("@/features/session/api", () => ({
  hasCap: () => true,
  obsMode: () => "full",
  useUIContext: () => ({ tier: "enterprise", role: "admin", caps: ["observability"] }),
}));

vi.mock("@/features/observe/live/use-live-topic", () => ({
  LiveStatusBadge: () => <span>Live</span>,
  useLiveTopic: () => ({
    data: {
      instance: "inst-1",
      scope: "replica",
      replicas: [],
      models: [],
      servers: [],
      groups: [],
      gpus: [],
      nodes: [],
      sinks: [],
      deployments: { engines: [], containers: [], docker_errors: [], clusters: [] },
      generated_at: "2026-12-09T00:00:00Z",
    },
    isLoading: false,
    isError: false,
    mode: "sse",
    ageSeconds: 0,
    refetch: vi.fn(),
  }),
}));

vi.mock("@/features/observability/api", () => ({
  gpuHistoryQuery: () => ({
    queryKey: ["observability", "gpu-history", "1h"],
    queryFn: async () => ({}),
  }),
}));

vi.mock("@tanstack/react-query", async () => {
  const actual =
    await vi.importActual<typeof import("@tanstack/react-query")>("@tanstack/react-query");
  return {
    ...actual,
    useQuery: () => ({
      data: {
        timeframe: "1h",
        gpus: [
          {
            host: "gpu-node-a",
            gpu_index: 0,
            series: [{ timestamp: "2026-12-09T05:00:00Z", util_avg: 64.5, mem_pct_avg: 48.2 }],
          },
          {
            host: "gpu-node-a",
            gpu_index: 1,
            series: [{ timestamp: "2026-12-09T05:00:00Z", util_avg: 12.0, mem_pct_avg: 30.0 }],
          },
        ],
        nodes: [],
      },
      isLoading: false,
      isError: false,
    }),
  };
});

vi.mock("@/components/chart/uplot-chart", () => ({
  UPlotChart: ({ label, data }: { label: string; data: unknown[] }) => {
    chartCalls.push({ label, data });
    return <div data-testid="uplot">{label}</div>;
  },
  axis: () => ({}),
  smoothPath: () => null,
  token: () => "#fff",
  ts: (s: string) => Date.parse(s) / 1000,
}));

vi.mock("@/features/observability/tab-hardware", () => ({
  DeploymentsTab: () => <div />,
  GatewayTab: () => <div />,
  GpusTab: () => <div />,
  InfrastructureTab: () => <div />,
}));

import { InfrastructurePage } from "@/features/observe/infrastructure/infrastructure-page";

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

describe("InfrastructurePage GPU history panels", () => {
  it("renders backend host and gpu_index instead of undefined and maps util_avg/mem_pct_avg", () => {
    chartCalls.length = 0;
    render(<InfrastructurePage />, { wrapper });

    expect(screen.getByText("gpu-node-a · GPU 0 · GPU history (1h)")).toBeInTheDocument();
    expect(screen.getByText("gpu-node-a · GPU 1 · GPU history (1h)")).toBeInTheDocument();
    expect(screen.queryByText(/undefined/)).not.toBeInTheDocument();

    expect(chartCalls[0]?.data[1]).toEqual([64.5]);
    expect(chartCalls[0]?.data[2]).toEqual([48.2]);
  });
});
