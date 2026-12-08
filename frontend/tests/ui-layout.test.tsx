import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { Dialog } from "@/components/ui/dialog";
import { Select } from "@/components/ui/field";
import { Segmented } from "@/components/ui/segmented";
import { Tabs } from "@/components/ui/tabs";
import type { BoardRow } from "@/features/dashboard/fleet";
import { FleetBoard } from "@/features/dashboard/fleet-board";
import { KpiBand } from "@/features/dashboard/kpi-band";
import { SortTable } from "@/features/observability/sort-table";
import { GpusTab, GroupsTab } from "@/features/observability/tab-hardware";
import type { ObsPayload } from "@/features/observability/types";

vi.mock("@/features/session/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/session/api")>();
  return {
    ...actual,
    useUIContext: () => ({
      version: "2.1.0",
      user: { id: "1", email: "a@b.c", role: "manager", is_superuser: false },
      caps: { observability: true },
      tier: "enterprise",
      registration: false,
      remember_days: 7,
      allow_insecure_http: false,
      scope_options: [],
    }),
  };
});

function SelectDemo() {
  const [val, setVal] = useState("");
  return (
    <Select aria-label="Project type" value={val} onChange={(e) => setVal(e.target.value)}>
      <option value="">All types</option>
      <option value="user">Personal</option>
      <option value="project">Team</option>
    </Select>
  );
}

describe("Observe layout enhancements", () => {
  it("highlights active tab clearly with accent styling", () => {
    render(
      <Tabs
        value="groups"
        onValueChange={() => {}}
        label="Sections"
        tabs={[
          { value: "models", label: "Models" },
          { value: "groups", label: "Groups" },
        ]}
      />,
    );
    const active = screen.getByRole("tab", { name: "Groups" });
    expect(active).toHaveAttribute("aria-selected", "true");
    expect(active.className).toContain("data-[selected]:bg-accent-soft");
    expect(active.className).toContain("data-[selected]:text-accent-fg");
  });

  it("paginates SortTable rows across pages", () => {
    const rows = Array.from({ length: 20 }, (_, i) => ({ id: `row-${i}`, val: i }));
    render(
      <SortTable
        caption="Items"
        rows={rows}
        storageKey="test.sorttable.page"
        initialSort={{ id: "id", desc: false }}
        rowKey={(r) => r.id}
        columns={[{ id: "id", header: "ID", cell: (r) => r.id }]}
      />,
    );
    expect(screen.getByText("row-0")).toBeInTheDocument();
    expect(screen.queryByText("row-15")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /next/i }));
    expect(screen.getByText("row-15")).toBeInTheDocument();
  });

  it("renders Groups cards in a compact 4-column desktop grid and Gpus tables side-by-side", () => {
    const payload: ObsPayload = {
      generated_at: "2026-12-08T00:00:00Z",
      instance: "gw-1",
      replicas: ["gw-1"],
      scope: "replica",
      models: [],
      servers: [],
      groups: [1, 2, 3, 4].map((n) => ({
        group: `model-${n}`,
        instances: [
          {
            server: "159",
            server_type: "vllm",
            model: `model-${n}`,
            gpu_attribution: "process",
            model_vram_mib: 4096,
            gpu_note: `GPU${n - 1}`,
            has_traffic: false,
            rps_60s: 0,
            tok_s_throughput: 0,
            waiting: 0,
            generating: 0,
            server_waiting: 0,
            server_running: 0,
            server_rps: 0,
            server_tok_s: 0,
            kv_cache_pct: null,
          },
        ],
        totals: {
          rps_60s: 0,
          tok_s: 0,
          waiting: 0,
          generating: 0,
          server_waiting: 0,
          vram_used_mib: 4096,
          vram_total_mib: 98304,
          vram_pct: 4.2,
          gpu_util_avg_pct: 10,
          gpu_count: 1,
          instance_count: 1,
        },
      })),
      gpus: [
        {
          name: "Neysa159",
          source: "agent",
          url: "http://10.7.10.25:9835",
          status: "ok",
          gpus: [
            {
              index: 0,
              util_pct: 12,
              mem_used_mib: 4096,
              mem_total_mib: 98304,
              temp_c: 38,
              power_w: 92,
              power_limit_w: 600,
              processes: [
                {
                  pid: 100,
                  name: "VLLM::EngineCore",
                  engine: "vllm",
                  model_hint: "model-1",
                  server: "159",
                  used_mib: 4096,
                },
              ],
            },
          ],
        },
      ],
      nodes: [],
      sinks: [],
      process: {},
    };

    const qc = new QueryClient();
    const { container } = render(
      <QueryClientProvider client={qc}>
        <GroupsTab live={payload} />
        <GpusTab live={payload} showAdmin={false} />
      </QueryClientProvider>,
    );

    expect(container.querySelector(".lg\\:grid-cols-4")).not.toBeNull();
    expect(container.querySelector(".md\\:grid-cols-2")).not.toBeNull();
    expect(screen.getByText("GPUs (1)")).toBeInTheDocument();
    expect(screen.getByText("Processes (1)")).toBeInTheDocument();
  });

  it("paginates FleetBoard rows and resets to page 1 on tab switch", () => {
    const rows: BoardRow[] = Array.from({ length: 15 }, (_, i) => {
      const n = i + 1;
      const serving = n > 12;
      return {
        key: `srv-${n}/model-${n}`,
        name: `model-${n}`,
        detail: `vllm · srv-${n}`,
        word: serving ? "OK" : "IDLE",
        tone: serving ? "ok" : "idle",
        attention: false,
        serving,
        ttft: serving ? 120 : null,
        kv: serving ? 45 : null,
        queue: serving ? 1 : null,
        tokS: serving ? 80 : null,
        latency: null,
        platforms: [],
      };
    });

    render(<FleetBoard modelRows={rows} loading={false} />);

    const allTab = screen.getByRole("tab", { name: /all\s+15/i });
    expect(allTab).toHaveAttribute("aria-selected", "true");
    expect(allTab.className).toContain("bg-accent-soft");
    expect(allTab.className).toContain("text-accent-fg");

    expect(screen.getByText("model-1")).toBeInTheDocument();
    expect(screen.getByText("model-10")).toBeInTheDocument();
    expect(screen.queryByText("model-11")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        (_, el) => el?.tagName === "SPAN" && /^Page 1 of 2\b/.test(el.textContent ?? ""),
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /next/i }));

    expect(screen.queryByText("model-1")).not.toBeInTheDocument();
    expect(screen.getByText("model-11")).toBeInTheDocument();
    expect(screen.getByText("model-15")).toBeInTheDocument();
    expect(
      screen.getByText(
        (_, el) => el?.tagName === "SPAN" && /^Page 2 of 2\b/.test(el.textContent ?? ""),
      ),
    ).toBeInTheDocument();

    const servingTab = screen.getByRole("tab", { name: /serving\s+3/i });
    fireEvent.click(servingTab);

    expect(servingTab).toHaveAttribute("aria-selected", "true");
    expect(servingTab.className).toContain("bg-accent-soft");
    expect(servingTab.className).toContain("text-accent-fg");
    expect(screen.getByRole("table").closest(".overflow-x-auto")?.className).toContain(
      "lg:min-h-[40rem]",
    );
    expect(screen.queryByText("model-1")).not.toBeInTheDocument();
    expect(screen.getByText("model-13")).toBeInTheDocument();
    expect(screen.getByText("model-14")).toBeInTheDocument();
    expect(screen.getByText("model-15")).toBeInTheDocument();

    // Switching back to All confirms page state was reset to page 1
    fireEvent.click(screen.getByRole("tab", { name: /all\s+15/i }));
    expect(screen.getByText("model-1")).toBeInTheDocument();
    expect(
      screen.getByText(
        (_, el) => el?.tagName === "SPAN" && /^Page 1 of 2\b/.test(el.textContent ?? ""),
      ),
    ).toBeInTheDocument();
  });

  it("renders Dialog title with visible ink color and no text-base collision", () => {
    render(
      <Dialog open onOpenChange={() => {}} title="Model permissions · Default Team">
        <p>Body</p>
      </Dialog>,
    );
    const heading = screen.getByRole("heading", { name: "Model permissions · Default Team" });
    expect(heading.className).toContain("text-ink");
    expect(heading.className).not.toContain("text-base");
  });

  it("renders Select with primary-shade highlight classes and handles option changes", async () => {
    const user = userEvent.setup();
    render(<SelectDemo />);
    const trigger = screen.getByRole("combobox", { name: "Project type" });
    expect(trigger).toHaveTextContent("All types");

    await user.click(trigger);
    const personal = await screen.findByRole("option", { name: "Personal" });
    expect(personal.className).toContain("data-[highlighted]:bg-accent-soft");
    expect(personal.className).toContain("data-[highlighted]:text-accent-fg");

    await user.click(personal);
    expect(trigger).toHaveTextContent("Personal");
  });

  it("renders Segmented buttons fullWidth when requested and w-fit by default", () => {
    const { container, rerender } = render(
      <Segmented
        label="Mode"
        value="a"
        onChange={() => {}}
        options={[
          { value: "a", label: "By type" },
          { value: "b", label: "Pick server" },
        ]}
      />,
    );
    expect(container.querySelector("fieldset")?.className).toContain("w-fit");

    rerender(
      <Segmented
        label="Mode"
        fullWidth
        value="a"
        onChange={() => {}}
        options={[
          { value: "a", label: "By type" },
          { value: "b", label: "Pick server" },
        ]}
      />,
    );
    expect(container.querySelector("fieldset")?.className).toContain("w-full");
    for (const btn of screen.getAllByRole("button")) {
      expect(btn.className).toContain("flex-1");
    }
  });

  it("renders KpiBand label/sub on the left and right-aligned bold readout on the right", () => {
    const { container } = render(
      <KpiBand
        range="24h"
        overview={{
          generated_at: "2026-12-08T00:00:00Z",
          uptime_seconds: 100,
          range: "24h",
          headline: {
            range: "24h",
            requests: 42,
            errors: 1,
            error_rate: 0.02,
            tokens: 1000,
            avg_rps: 0.5,
            requests_delta_pct: 12,
            tokens_delta_pct: 5,
            ttft_p50_ms: 80,
            ttft_p90_ms: 150,
            avg_ttft_ms: 90,
          },
          month_cost_usd: 1.5,
          alerts: { budgets: [], expiring_keys: [] },
          cache: { entries: 0, hits: 0, tokens_saved: 0 },
          security: { audit_enabled: true, denied_24h: 0, errors_24h: 0, recent: [] },
          backends: [
            {
              name: "vllm-1",
              backend_type: "vllm",
              models: 2,
              state: "closed",
              avg_latency_ms: 10,
            },
          ],
        }}
      />,
    );
    const label = screen.getByText("Requests · 24h");
    expect(label.className).toContain("col-start-1");
    const boldVal = container.querySelector("dd.col-start-2.text-right.font-bold");
    expect(boldVal).not.toBeNull();
    expect(boldVal?.textContent).toBe("42");
  });
});
