import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { TracesTab } from "@/features/observability/tab-ops";

const trace = (over: Record<string, unknown>) => ({
  request_id: "req-1",
  timestamp: "2026-12-11T08:00:00Z",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  duration_ms: 42,
  ttft_ms: 10,
  input_tokens: 5,
  output_tokens: 7,
  total_tokens: 12,
  cost_usd: 0.001,
  cache_hit: false,
  error_type: null,
  phases: { "gateway.vision": 3.1 },
  ...over,
});

describe("TracesTab kind", () => {
  it("marks gateway-initiated internal traces with a badge", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json([
          trace({ kind: "internal", model: "gpt-4o", request_id: "req-inner" }),
          trace({ request_id: "req-user" }),
        ]),
      ),
    );
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    try {
      render(
        <QueryClientProvider client={qc}>
          <TracesTab />
        </QueryClientProvider>,
      );
      await waitFor(() => expect(screen.getByText("internal")).toBeInTheDocument());
      expect(screen.getAllByText("gpt-4o-mini")).toHaveLength(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
