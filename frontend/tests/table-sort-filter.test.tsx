import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { type Column, DataTable } from "@/components/ui/data-table";
import type { BoardRow } from "@/features/dashboard/fleet";
import { FleetBoard } from "@/features/dashboard/fleet-board";
import { SortTable } from "@/features/observability/sort-table";

interface SampleRow {
  id: string;
  name: string | null | undefined;
  score: number | null | undefined;
  kind?: string;
}

function bodyRowTexts(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("tbody tr")).map(
    (tr) => tr.querySelector("td")?.textContent?.trim() ?? "",
  );
}

function makeBoardRow(overrides: Partial<BoardRow> & { key: string; name: string }): BoardRow {
  return {
    detail: "vllm · srv-1",
    word: "OK",
    tone: "ok",
    attention: false,
    serving: true,
    ttft: 100,
    kv: 40,
    queue: 1,
    tokS: 50,
    latency: null,
    platforms: [],
    ...overrides,
  };
}

describe("Table sorting and filtering", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    cleanup();
  });

  describe("DataTable", () => {
    const columns: Column<SampleRow>[] = [
      {
        id: "name",
        header: "Name",
        cell: (r) => r.name ?? "—",
        sortValue: (r) => r.name,
      },
      {
        id: "score",
        header: "Score",
        cell: (r) => (r.score == null ? "—" : String(r.score)),
        sortValue: (r) => r.score,
        align: "right",
      },
    ];

    it("starts with aria-sort='none' and ArrowUpDown, then cycles ascending and descending", () => {
      const rows: SampleRow[] = [
        { id: "r1", name: "beta", score: 20 },
        { id: "r2", name: "alpha", score: 5 },
        { id: "r3", name: "gamma", score: 10 },
      ];

      const { container } = render(
        <DataTable caption="Models" rows={rows} rowKey={(r) => r.id} columns={columns} />,
      );

      const scoreBtn = screen.getByRole("button", { name: "Score" });
      const scoreTh = scoreBtn.closest("th");
      expect(scoreTh).toHaveAttribute("aria-sort", "none");
      expect(scoreTh?.querySelector("svg.lucide-arrow-up-down")).not.toBeNull();
      expect(scoreTh?.querySelector("svg.lucide-arrow-up")).toBeNull();
      expect(scoreTh?.querySelector("svg.lucide-arrow-down")).toBeNull();

      expect(bodyRowTexts(container)).toEqual(["beta", "alpha", "gamma"]);

      fireEvent.click(scoreBtn);
      expect(scoreTh).toHaveAttribute("aria-sort", "ascending");
      expect(scoreTh?.querySelector("svg.lucide-arrow-up")).not.toBeNull();
      expect(scoreTh?.querySelector("svg.lucide-arrow-up-down")).toBeNull();
      expect(bodyRowTexts(container)).toEqual(["alpha", "gamma", "beta"]);

      fireEvent.click(scoreBtn);
      expect(scoreTh).toHaveAttribute("aria-sort", "descending");
      expect(scoreTh?.querySelector("svg.lucide-arrow-down")).not.toBeNull();
      expect(bodyRowTexts(container)).toEqual(["beta", "gamma", "alpha"]);
    });

    it("keeps nullish values at the bottom in both ascending and descending sort", () => {
      const rows: SampleRow[] = [
        { id: "null-name", name: null, score: 10 },
        { id: "null-score", name: "beta", score: null },
        { id: "both-set", name: "alpha", score: 20 },
        { id: "undef-both", name: undefined, score: undefined },
      ];

      const { container } = render(
        <DataTable
          caption="Nullable metrics"
          rows={rows}
          rowKey={(r) => r.id}
          columns={[
            {
              id: "id",
              header: "ID",
              cell: (r) => r.id,
            },
            ...columns,
          ]}
        />,
      );

      const scoreBtn = screen.getByRole("button", { name: "Score" });
      fireEvent.click(scoreBtn);
      expect(bodyRowTexts(container)).toEqual([
        "null-name",
        "both-set",
        "null-score",
        "undef-both",
      ]);

      fireEvent.click(scoreBtn);
      expect(bodyRowTexts(container)).toEqual([
        "both-set",
        "null-name",
        "null-score",
        "undef-both",
      ]);

      const nameBtn = screen.getByRole("button", { name: "Name" });
      fireEvent.click(nameBtn);
      expect(bodyRowTexts(container)).toEqual([
        "both-set",
        "null-score",
        "null-name",
        "undef-both",
      ]);

      fireEvent.click(nameBtn);
      expect(bodyRowTexts(container)).toEqual([
        "null-score",
        "both-set",
        "null-name",
        "undef-both",
      ]);
    });

    it("filters rows cleanly with searchText and resets to page 1", () => {
      const rows: SampleRow[] = [
        { id: "1", name: "llama-8b", score: 10, kind: "vllm" },
        { id: "2", name: "qwen-32b", score: 20, kind: "sglang" },
        { id: "3", name: "mistral-7b", score: 30, kind: "vllm" },
      ];

      const { container } = render(
        <DataTable
          caption="Deployments"
          rows={rows}
          rowKey={(r) => r.id}
          columns={columns}
          pageSize={2}
          searchText={(r) => `${r.name ?? ""} ${r.kind ?? ""}`}
          searchLabel="Filter deployments"
        />,
      );

      expect(bodyRowTexts(container)).toEqual(["llama-8b", "qwen-32b"]);
      fireEvent.click(screen.getByRole("button", { name: /next/i }));
      expect(bodyRowTexts(container)).toEqual(["mistral-7b"]);

      const search = screen.getByRole("searchbox", { name: "Filter deployments" });
      fireEvent.change(search, { target: { value: "vllm" } });
      expect(bodyRowTexts(container)).toEqual(["llama-8b", "mistral-7b"]);

      fireEvent.change(search, { target: { value: "missing-model" } });
      expect(screen.getByText(/Nothing matches “missing-model”\./)).toBeInTheDocument();

      fireEvent.change(search, { target: { value: "" } });
      expect(bodyRowTexts(container)).toEqual(["llama-8b", "qwen-32b"]);
    });
  });

  describe("SortTable", () => {
    it("sorts ascending/descending on header click and keeps nullish string values at the bottom", () => {
      const rows = [
        { id: "r-null", label: null as string | null | undefined, rank: 1 },
        { id: "r-beta", label: "beta", rank: 2 },
        { id: "r-alpha", label: "alpha", rank: 3 },
        { id: "r-undef", label: undefined as string | null | undefined, rank: 4 },
      ];

      const { container } = render(
        <SortTable
          caption="Models"
          rows={rows}
          storageKey="test.sorttable.nullish"
          initialSort={{ id: "rank", desc: false }}
          rowKey={(r) => r.id}
          columns={[
            { id: "id", header: "ID", cell: (r) => r.id },
            {
              id: "label",
              header: "Label",
              cell: (r) => r.label ?? "—",
              value: (r) => r.label,
            },
            {
              id: "rank",
              header: "Rank",
              cell: (r) => String(r.rank),
              value: (r) => r.rank,
            },
          ]}
        />,
      );

      expect(bodyRowTexts(container)).toEqual(["r-null", "r-beta", "r-alpha", "r-undef"]);

      const labelBtn = screen.getByRole("button", { name: "Label" });
      const labelTh = labelBtn.closest("th");

      // First click on an inactive column sorts descending; nullish values stay last
      fireEvent.click(labelBtn);
      expect(labelTh).toHaveAttribute("aria-sort", "descending");
      expect(bodyRowTexts(container)).toEqual(["r-beta", "r-alpha", "r-null", "r-undef"]);

      // Second click sorts ascending; null does NOT sort before "alpha"
      fireEvent.click(labelBtn);
      expect(labelTh).toHaveAttribute("aria-sort", "ascending");
      expect(bodyRowTexts(container)).toEqual(["r-alpha", "r-beta", "r-null", "r-undef"]);
    });
  });

  describe("FleetBoard", () => {
    it("sorts rows ascending and descending when clicking Model or TTFT p50", () => {
      const rows: BoardRow[] = [
        makeBoardRow({ key: "s1/gamma", name: "gamma-model", ttft: 40 }),
        makeBoardRow({ key: "s2/alpha", name: "alpha-model", ttft: null }),
        makeBoardRow({ key: "s3/beta", name: "beta-model", ttft: 120 }),
      ];

      const { container } = render(<FleetBoard modelRows={rows} loading={false} />);

      const getModelNames = () =>
        Array.from(container.querySelectorAll("tbody tr")).map(
          (tr) => tr.querySelector("td p")?.textContent?.trim() ?? "",
        );

      const modelBtn = screen.getByRole("button", { name: "Model" });
      const modelTh = modelBtn.closest("th");
      expect(modelTh).toHaveAttribute("aria-sort", "none");

      fireEvent.click(modelBtn);
      expect(modelTh).toHaveAttribute("aria-sort", "ascending");
      expect(getModelNames()).toEqual(["alpha-model", "beta-model", "gamma-model"]);

      fireEvent.click(modelBtn);
      expect(modelTh).toHaveAttribute("aria-sort", "descending");
      expect(getModelNames()).toEqual(["gamma-model", "beta-model", "alpha-model"]);

      const ttftBtn = screen.getByRole("button", { name: "TTFT p50" });
      const ttftTh = ttftBtn.closest("th");
      fireEvent.click(ttftBtn);
      expect(ttftTh).toHaveAttribute("aria-sort", "ascending");
      expect(getModelNames()).toEqual(["gamma-model", "beta-model", "alpha-model"]);

      fireEvent.click(ttftBtn);
      expect(ttftTh).toHaveAttribute("aria-sort", "descending");
      expect(getModelNames()).toEqual(["beta-model", "gamma-model", "alpha-model"]);
    });

    it("filters matching models on search input and resets page to 1", () => {
      const rows: BoardRow[] = [
        ...Array.from({ length: 12 }, (_, i) => {
          const n = String(i + 1).padStart(2, "0");
          return makeBoardRow({
            key: `srv-${n}/llama-${n}`,
            name: `llama-${n}`,
            detail: `vllm · srv-${n}`,
          });
        }),
        ...Array.from({ length: 3 }, (_, i) => {
          const n = String(i + 13).padStart(2, "0");
          return makeBoardRow({
            key: `srv-${n}/qwen-${n}`,
            name: `qwen-${n}`,
            detail: `sglang · srv-${n}`,
          });
        }),
      ];

      render(<FleetBoard modelRows={rows} loading={false} />);

      expect(screen.getByText("llama-01")).toBeInTheDocument();
      expect(screen.queryByText("llama-11")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: /next/i }));
      expect(screen.queryByText("llama-01")).not.toBeInTheDocument();
      expect(screen.getByText("llama-11")).toBeInTheDocument();
      expect(screen.getByText("qwen-15")).toBeInTheDocument();

      const search = screen.getByRole("searchbox", { name: "Filter models" });
      fireEvent.change(search, { target: { value: "llama" } });

      // Filtering resets page back to 1 and keeps pagination accurate for 12 matching rows
      expect(screen.getByText("llama-01")).toBeInTheDocument();
      expect(screen.queryByText("llama-11")).not.toBeInTheDocument();
      expect(screen.queryByText("qwen-15")).not.toBeInTheDocument();
      expect(
        screen.getByText(
          (_, el) => el?.tagName === "SPAN" && /^Page 1 of 2\b/.test(el.textContent ?? ""),
        ),
      ).toBeInTheDocument();

      const tbody = screen.getByRole("table").querySelector("tbody");
      expect(tbody).not.toBeNull();
      expect(within(tbody as HTMLElement).getAllByRole("row")).toHaveLength(10);

      fireEvent.change(search, { target: { value: "qwen" } });
      expect(screen.queryByText("llama-01")).not.toBeInTheDocument();
      expect(screen.getByText("qwen-13")).toBeInTheDocument();
      expect(screen.getByText("qwen-15")).toBeInTheDocument();
    });

    it("shows the Models/Servers switch in the same panel when both datasets have rows", () => {
      const models: BoardRow[] = [makeBoardRow({ key: "s1/llama", name: "llama-3" })];
      const servers: BoardRow[] = [
        makeBoardRow({ key: "srv-a", name: "vllm-prod", latency: 210, tokS: null }),
      ];

      render(<FleetBoard modelRows={models} serverRows={servers} loading={false} />);

      const panel = screen.getByRole("region", { name: /by status/i });
      expect(screen.getByRole("heading", { name: "Models by status" })).toBeInTheDocument();

      const switchTabs = within(panel)
        .getAllByRole("tab")
        .filter((t) => ["Models", "Servers"].includes(t.textContent?.trim() ?? ""));
      expect(switchTabs.map((t) => t.textContent?.trim())).toEqual(["Models", "Servers"]);
      expect(screen.getByRole("tab", { name: "Models" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByText("llama-3")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("tab", { name: "Servers" }));

      expect(screen.getByRole("heading", { name: "Servers by status" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Servers" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByText("vllm-prod")).toBeInTheDocument();
      expect(screen.queryByText("llama-3")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Server" })).toBeInTheDocument();
    });

    it("keeps one panel for both views", () => {
      const models: BoardRow[] = [makeBoardRow({ key: "s1/llama", name: "llama-3" })];
      const servers: BoardRow[] = [makeBoardRow({ key: "srv-a", name: "vllm-prod", latency: 50 })];

      const { container } = render(
        <FleetBoard modelRows={models} serverRows={servers} loading={false} />,
      );
      const sections = () => container.querySelectorAll("section").length;

      expect(sections()).toBe(1);
      fireEvent.click(screen.getByRole("tab", { name: "Servers" }));
      expect(sections()).toBe(1);
    });

    it("keeps the Models and Servers tabs and shows Models by status when only model rows exist", () => {
      const models: BoardRow[] = [makeBoardRow({ key: "s1/llama", name: "llama-3" })];

      render(<FleetBoard modelRows={models} serverRows={[]} loading={false} />);

      expect(screen.getByRole("heading", { name: "Models by status" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Models" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByRole("tab", { name: "Servers" })).toHaveAttribute(
        "aria-selected",
        "false",
      );
    });

    it("keeps the Models and Servers tabs and falls back to Servers by status when only server rows exist", () => {
      const servers: BoardRow[] = [
        makeBoardRow({ key: "srv-a", name: "vllm-prod", latency: 210, tokS: null }),
      ];

      render(<FleetBoard serverRows={servers} loading={false} />);

      const panel = screen.getByRole("region", { name: /by status/i });
      expect(screen.getByRole("heading", { name: "Servers by status" })).toBeInTheDocument();
      const switchTabs = within(panel)
        .getAllByRole("tab")
        .filter((t) => ["Models", "Servers"].includes(t.textContent?.trim() ?? ""));
      expect(switchTabs).toHaveLength(2);
      expect(screen.getByRole("tab", { name: "Servers" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByText("vllm-prod")).toBeInTheDocument();
    });

    it("defaults to models when model rows arrive after a servers-only view", () => {
      const servers: BoardRow[] = [makeBoardRow({ key: "srv-a", name: "vllm-prod", latency: 5 })];
      const models: BoardRow[] = [makeBoardRow({ key: "s1/llama", name: "llama-3" })];

      const { rerender } = render(<FleetBoard serverRows={servers} loading={false} />);
      expect(screen.getByRole("heading", { name: "Servers by status" })).toBeInTheDocument();

      rerender(<FleetBoard modelRows={models} serverRows={servers} loading={false} />);
      expect(screen.getByRole("heading", { name: "Models by status" })).toBeInTheDocument();
      expect(screen.getByRole("tab", { name: "Models" })).toHaveAttribute("aria-selected", "true");
    });
  });
});
