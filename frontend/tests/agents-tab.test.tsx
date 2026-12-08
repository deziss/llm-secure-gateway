import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { AgentsTab, anomalyMapFrom } from "@/features/observability/tab-agents";

function wrapWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("AgentsTab", () => {
  it("normalizes both record and array anomaly payloads", () => {
    expect(anomalyMapFrom(undefined).size).toBe(0);
    expect(anomalyMapFrom({}).size).toBe(0);
    const fromDict = anomalyMapFrom({
      "run-1": [{ type: "loop", note: "5x tool" }],
    });
    expect(fromDict.get("run-1")).toHaveLength(1);
    const fromArr = anomalyMapFrom([{ run_id: "run-2", type: "cost_spike", note: "6x" }]);
    expect(fromArr.get("run-2")).toHaveLength(1);
  });

  it("renders without crashing when backend returns dict anomalies and agent runs", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      let body: unknown = {};
      if (url.includes("/agents/summary")) {
        body = {
          active_runs: 1,
          runs_1h: 2,
          agents: [
            {
              agent: "coder",
              runs_1h: 2,
              errors_1h: 0,
              tokens_1h: 400,
              cost_1h_usd: 0.0123,
            },
          ],
        };
      } else if (url.includes("/agent-insights")) {
        body = {
          anomalies: {
            "run-1": [{ type: "loop", note: "5x consecutive tool" }],
          },
          leaderboards: {
            window_h: 24,
            tools: [],
            spend_by_agent: [],
            model_reliability: [],
            totals: { runs: 2, cost_usd: 0.0123, wasted_spend_usd: 0 },
          },
        };
      } else if (url.includes("/agent-runs")) {
        body = {
          runs: [
            {
              run_id: "run-1",
              agent: "coder",
              parent_agent: null,
              session_key: null,
              owner_id: "proj-1",
              status: "completed",
              requests: 3,
              errors: 0,
              tokens_in: 300,
              tokens_out: 100,
              cost_usd: 0.0123,
              first_ts: "2026-12-08T08:00:00Z",
              last_ts: "2026-12-08T08:00:10Z",
              handoffs: [],
            },
          ],
        };
      }
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    try {
      wrapWithQuery(<AgentsTab />);
      await waitFor(() => {
        expect(screen.getAllByText("coder").length).toBeGreaterThan(0);
      });
      expect(screen.getByText("loop")).toBeInTheDocument();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
