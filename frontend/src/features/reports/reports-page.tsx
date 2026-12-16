import { useQuery } from "@tanstack/react-query";
import { Download, FileBarChart, RefreshCw } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { Tabs } from "@/components/ui/tabs";
import { fmtMoney, fmtMs, fmtNumber, fmtPct } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { downloadPdf, reportDataQuery, requestPdf } from "./api";
import {
  customReady,
  fmtPeriod,
  fmtRate,
  fmtToks,
  memToUnit,
  pinTime,
  RANGE_OPTIONS,
  toDateInput,
  toTimeInput,
} from "./logic";
import type {
  ReportFilters,
  ReportGpuRow,
  ReportMem,
  ReportModelRow,
  ReportNodeRow,
  ReportRange,
  ReportServerRow,
} from "./types";

type MemUnit = "mib" | "gb" | "gib";

const MEM_UNITS: readonly { value: MemUnit; label: string }[] = [
  { value: "mib", label: "MiB" },
  { value: "gb", label: "GB" },
  { value: "gib", label: "GiB" },
];

type BoardTab = "servers" | "models" | "gpus" | "nodes";

function MemCell({
  used,
  total,
  unit,
  pct,
}: {
  used: ReportMem;
  total: ReportMem;
  unit: MemUnit;
  pct?: number | null;
}) {
  if (used.mib == null && pct != null) return <>{fmtPct(pct)}</>;
  if (used.mib == null && total.mib == null) return <>—</>;
  return (
    <>
      {memToUnit(used, unit)}
      <span className="text-ink-faint"> / {memToUnit(total, unit)}</span>
    </>
  );
}

export function ReportsPage() {
  const now = useMemo(() => new Date(), []);
  const [range, setRange] = useState<ReportRange>("24h");
  const [startDate, setStartDate] = useState(() => toDateInput(new Date(now.getTime() - 864e5)));
  const [startClock, setStartClock] = useState(() => toTimeInput(new Date(now.getTime() - 864e5)));
  const [endDate, setEndDate] = useState(() => toDateInput(now));
  const [endClock, setEndClock] = useState(() => toTimeInput(now));
  const [memUnit, setMemUnit] = useState<MemUnit>("gib");
  const [generator, setGenerator] = useState("");
  const [tab, setTab] = useState<BoardTab>("servers");

  const custom = customReady(startDate, endDate, startClock, endClock);
  const filters: ReportFilters =
    range === "custom" ? { range, start: custom.start, end: custom.end } : { range };
  const report = useQuery({
    ...reportDataQuery(filters),
    enabled: range !== "custom" || custom.ready,
  });

  const pdf = useApiMutation(
    async () => {
      const resp = await requestPdf(filters, generator, "");
      downloadPdf(resp);
      return resp;
    },
    {
      success: (resp) =>
        resp.mode === "llm"
          ? `PDF narrated by ${resp.generated_by}`
          : "PDF downloaded (tables only)",
    },
  );

  const s = report.data?.summary;
  const generators = report.data?.generators ?? [];

  const serverCols = useMemo<Column<ReportServerRow>[]>(
    () => [
      { id: "server", header: "Server", cell: (r) => r.server, sortValue: (r) => r.server },
      {
        id: "type",
        header: "Type",
        cell: (r) => r.server_type ?? "—",
        sortValue: (r) => r.server_type,
      },
      {
        id: "requests",
        header: "Requests",
        align: "right",
        cell: (r) => fmtNumber(r.requests),
        sortValue: (r) => r.requests,
      },
      {
        id: "errors",
        header: "Errors",
        align: "right",
        cell: (r) => `${fmtNumber(r.errors)} (${fmtRate(r.error_rate)})`,
        sortValue: (r) => r.error_rate ?? 0,
      },
      {
        id: "tokens",
        header: "Tokens",
        align: "right",
        cell: (r) => fmtToks(r.total_tokens),
        sortValue: (r) => r.total_tokens,
      },
      {
        id: "cost",
        header: "Cost",
        align: "right",
        cell: (r) => fmtMoney(r.cost_usd),
        sortValue: (r) => r.cost_usd ?? 0,
      },
      {
        id: "ttft",
        header: "TTFT avg",
        align: "right",
        cell: (r) => fmtMs(r.avg_ttft_ms),
        sortValue: (r) => r.avg_ttft_ms,
      },
      {
        id: "dur",
        header: "Duration avg",
        align: "right",
        cell: (r) => fmtMs(r.avg_duration_ms),
        sortValue: (r) => r.avg_duration_ms,
      },
      {
        id: "gpu",
        header: "GPU util",
        align: "right",
        cell: (r) => fmtPct(r.gpu_util_avg_pct),
        sortValue: (r) => r.gpu_util_avg_pct,
      },
      {
        id: "gpumem",
        header: "GPU mem",
        align: "right",
        cell: (r) => <MemCell used={r.gpu_mem_used} total={r.gpu_mem_total} unit={memUnit} />,
        sortValue: (r) => r.gpu_mem_used.mib,
      },
      {
        id: "nodemem",
        header: "Host mem",
        align: "right",
        cell: (r) => <MemCell used={r.node_mem_used} total={r.node_mem_total} unit={memUnit} />,
        sortValue: (r) => r.node_mem_used.mib,
        className: "hidden lg:table-cell",
      },
    ],
    [memUnit],
  );

  const modelCols = useMemo<Column<ReportModelRow>[]>(
    () => [
      { id: "server", header: "Server", cell: (r) => r.server, sortValue: (r) => r.server },
      { id: "model", header: "Model", cell: (r) => r.model, sortValue: (r) => r.model },
      {
        id: "requests",
        header: "Requests",
        align: "right",
        cell: (r) => fmtNumber(r.requests),
        sortValue: (r) => r.requests,
      },
      {
        id: "errors",
        header: "Errors",
        align: "right",
        cell: (r) => `${fmtNumber(r.errors)} (${fmtRate(r.error_rate)})`,
        sortValue: (r) => r.error_rate ?? 0,
      },
      {
        id: "prompt",
        header: "Prompt",
        align: "right",
        cell: (r) => fmtToks(r.prompt_tokens),
        sortValue: (r) => r.prompt_tokens,
        className: "hidden md:table-cell",
      },
      {
        id: "completion",
        header: "Completion",
        align: "right",
        cell: (r) => fmtToks(r.completion_tokens),
        sortValue: (r) => r.completion_tokens,
        className: "hidden md:table-cell",
      },
      {
        id: "tokens",
        header: "Total",
        align: "right",
        cell: (r) => fmtToks(r.total_tokens),
        sortValue: (r) => r.total_tokens,
      },
      {
        id: "cost",
        header: "Cost",
        align: "right",
        cell: (r) => fmtMoney(r.cost_usd),
        sortValue: (r) => r.cost_usd ?? 0,
      },
      {
        id: "ttft",
        header: "TTFT avg",
        align: "right",
        cell: (r) => fmtMs(r.avg_ttft_ms),
        sortValue: (r) => r.avg_ttft_ms,
      },
      {
        id: "ttftp90",
        header: "TTFT p90",
        align: "right",
        cell: (r) => fmtMs(r.p90_ttft_ms),
        sortValue: (r) => r.p90_ttft_ms,
        className: "hidden lg:table-cell",
      },
      {
        id: "dur",
        header: "Duration avg",
        align: "right",
        cell: (r) => fmtMs(r.avg_duration_ms),
        sortValue: (r) => r.avg_duration_ms,
        className: "hidden lg:table-cell",
      },
      {
        id: "tps",
        header: "tok/s decode",
        align: "right",
        cell: (r) => (r.decode_tps == null ? "—" : fmtNumber(r.decode_tps)),
        sortValue: (r) => r.decode_tps,
      },
    ],
    [],
  );

  const gpuCols = useMemo<Column<ReportGpuRow>[]>(
    () => [
      { id: "host", header: "Host", cell: (r) => r.host, sortValue: (r) => r.host },
      {
        id: "gpu",
        header: "GPU",
        cell: (r) => (
          <span title={r.uuid}>
            #{r.gpu_index}
            <span className="ml-1 text-caption text-ink-faint">{r.uuid.slice(0, 8) || "—"}</span>
          </span>
        ),
        sortValue: (r) => `${r.host}#${r.gpu_index}`,
      },
      {
        id: "util",
        header: "Util avg",
        align: "right",
        cell: (r) => fmtPct(r.util_avg_pct),
        sortValue: (r) => r.util_avg_pct,
      },
      {
        id: "utilmax",
        header: "Util max",
        align: "right",
        cell: (r) => fmtPct(r.util_max_pct),
        sortValue: (r) => r.util_max_pct,
        className: "hidden md:table-cell",
      },
      {
        id: "mem",
        header: "Mem used / total",
        align: "right",
        cell: (r) => (
          <MemCell used={r.mem_used} total={r.mem_total} unit={memUnit} pct={r.mem_pct_avg} />
        ),
        sortValue: (r) => r.mem_used.mib ?? r.mem_pct_avg,
      },
      {
        id: "temp",
        header: "Temp",
        align: "right",
        cell: (r) => (r.temp_avg_c == null ? "—" : `${fmtNumber(r.temp_avg_c)} °C`),
        sortValue: (r) => r.temp_avg_c,
      },
      {
        id: "power",
        header: "Power",
        align: "right",
        cell: (r) => (r.power_avg_w == null ? "—" : `${fmtNumber(r.power_avg_w)} W`),
        sortValue: (r) => r.power_avg_w,
      },
      {
        id: "samples",
        header: "Samples",
        align: "right",
        cell: (r) => fmtNumber(r.samples),
        sortValue: (r) => r.samples,
        className: "hidden md:table-cell",
      },
    ],
    [memUnit],
  );

  const nodeCols = useMemo<Column<ReportNodeRow>[]>(
    () => [
      { id: "host", header: "Host", cell: (r) => r.host, sortValue: (r) => r.host },
      {
        id: "cpu",
        header: "CPU avg",
        align: "right",
        cell: (r) => fmtPct(r.cpu_avg_pct),
        sortValue: (r) => r.cpu_avg_pct,
      },
      {
        id: "mem",
        header: "Mem",
        align: "right",
        cell: (r) => (
          <MemCell used={r.mem_used} total={r.mem_total} unit={memUnit} pct={r.mem_pct_avg} />
        ),
        sortValue: (r) => r.mem_pct_avg,
      },
      {
        id: "disk",
        header: "Disk",
        align: "right",
        cell: (r) => fmtPct(r.disk_pct_avg),
        sortValue: (r) => r.disk_pct_avg,
      },
      {
        id: "load",
        header: "Load 1m",
        align: "right",
        cell: (r) => (r.load_1m_avg == null ? "—" : fmtNumber(r.load_1m_avg)),
        sortValue: (r) => r.load_1m_avg,
      },
      {
        id: "samples",
        header: "Samples",
        align: "right",
        cell: (r) => fmtNumber(r.samples),
        sortValue: (r) => r.samples,
        className: "hidden md:table-cell",
      },
    ],
    [memUnit],
  );

  return (
    <Page>
      <PageHeader
        title="Reports"
        description={
          report.data
            ? `${fmtPeriod(report.data.period_start)} – ${fmtPeriod(report.data.period_end)} (local) · generated ${fmtPeriod(s?.generated_at)}`
            : "Server, model, GPU and memory rollups. Download as a PDF, narrated by a gateway model."
        }
        actions={
          <>
            <Button
              variant="secondary"
              size="sm"
              onClick={() => void report.refetch()}
              disabled={!report.data}
              aria-label="Refresh report data"
            >
              <RefreshCw className="size-4" />
              Refresh
            </Button>
            <Button
              variant="primary"
              size="sm"
              loading={pdf.isPending}
              disabled={range === "custom" && !custom.ready}
              onClick={() => void pdf.mutateAsync()}
            >
              <Download className="size-4" />
              Download PDF
            </Button>
          </>
        }
      />

      <Panel>
        <div className="flex flex-wrap items-end gap-x-4 gap-y-3 p-4">
          <Segmented
            label="Report range"
            value={range}
            options={RANGE_OPTIONS}
            onChange={setRange}
          />
          {range === "custom" && (
            <div className="flex flex-wrap items-end gap-2">
              <Field label="From" className="gap-1">
                {(p) => (
                  <Input
                    {...p}
                    type="date"
                    value={startDate}
                    max={endDate}
                    onChange={(e) => setStartDate(e.target.value)}
                    className="w-auto"
                  />
                )}
              </Field>
              <Input
                type="time"
                value={startClock}
                onChange={(e) => setStartClock(e.target.value)}
                className="w-auto"
                aria-label="Start time"
              />
              <Field label="To" className="gap-1">
                {(p) => (
                  <Input
                    {...p}
                    type="date"
                    value={endDate}
                    min={startDate}
                    max={toDateInput(new Date())}
                    onChange={(e) => setEndDate(e.target.value)}
                    className="w-auto"
                  />
                )}
              </Field>
              <Input
                type="time"
                value={endClock}
                onChange={(e) => setEndClock(e.target.value)}
                className="w-auto"
                aria-label="End time"
              />
              <span className="pb-2 text-caption text-ink-faint">Your local time</span>
              {pinTime(startDate, startClock) && pinTime(endDate, endClock) && !custom.ready && (
                <span className="pb-2 text-caption text-down">Pick a start and end.</span>
              )}
            </div>
          )}
          <div className="ml-auto flex flex-wrap items-center gap-3">
            <Segmented
              label="Memory unit"
              value={memUnit}
              options={MEM_UNITS}
              onChange={setMemUnit}
            />
            <Select
              aria-label="PDF narrator model"
              value={generator}
              onChange={(e) => setGenerator(e.target.value)}
              className="w-auto min-w-52"
            >
              <option value="">No LLM — tables only</option>
              {generators.map((g) => (
                <option key={`${g.server}/${g.model}`} value={`${g.server} / ${g.model}`}>
                  {g.server} / {g.model}
                </option>
              ))}
            </Select>
          </div>
        </div>
      </Panel>

      {s && (
        <dl className="grid grid-cols-2 gap-4 rounded-panel bg-raised p-4 md:grid-cols-4 xl:grid-cols-8">
          <Stat
            label="Requests"
            value={fmtNumber(s.requests)}
            sub={`${s.servers} servers · ${s.models} models`}
          />
          <Stat label="Errors" value={fmtNumber(s.errors)} sub={fmtRate(s.error_rate)} />
          <Stat
            label="Tokens"
            value={fmtToks(s.total_tokens)}
            sub={`${fmtToks(s.prompt_tokens)} in / ${fmtToks(s.completion_tokens)} out`}
          />
          <Stat label="Cost" value={fmtMoney(s.cost_usd)} />
          <Stat
            label="TTFT avg"
            value={fmtMs(s.avg_ttft_ms)}
            sub={`Duration ${fmtMs(s.avg_duration_ms)}`}
          />
          <Stat label="GPU util" value={fmtPct(s.gpu_util_avg_pct)} />
          <Stat
            label="GPU mem"
            value={<MemCell used={s.gpu_mem_used} total={s.gpu_mem_total} unit={memUnit} />}
          />
          <Stat
            label="Host CPU / mem"
            value={fmtPct(s.node_cpu_avg_pct)}
            sub={<MemCell used={s.node_mem_used} total={s.node_mem_total} unit={memUnit} />}
          />
        </dl>
      )}

      <Panel>
        <PanelHeader
          title="Breakdown"
          icon={<FileBarChart />}
          description="Sortable and filterable. Figures match the PDF."
          actions={
            pdf.data ? (
              <Badge tone={pdf.data.mode === "llm" ? "ok" : "neutral"}>
                {pdf.data.mode === "llm"
                  ? `Last PDF: ${pdf.data.generated_by}`
                  : "Last PDF: tables only"}
              </Badge>
            ) : null
          }
        />
        <Tabs
          label="Report sections"
          value={tab}
          onValueChange={setTab}
          tabs={[
            { value: "servers", label: "Servers", count: report.data?.servers.length },
            { value: "models", label: "Models", count: report.data?.models.length },
            { value: "gpus", label: "GPUs", count: report.data?.gpus.length },
            { value: "nodes", label: "Hosts", count: report.data?.nodes.length },
          ]}
        />
        <div className="p-2">
          {tab === "servers" && (
            <DataTable
              rows={report.data?.servers}
              columns={serverCols}
              rowKey={(r) => r.server}
              loading={report.isLoading}
              empty="No server traffic in this period."
              searchText={(r) => `${r.server} ${r.server_type ?? ""}`}
              initialSort={{ id: "requests", desc: true }}
              caption="Traffic by server"
            />
          )}
          {tab === "models" && (
            <DataTable
              rows={report.data?.models}
              columns={modelCols}
              rowKey={(r) => `${r.server}/${r.model}`}
              loading={report.isLoading}
              empty="No model traffic in this period."
              searchText={(r) => `${r.server} ${r.model}`}
              initialSort={{ id: "requests", desc: true }}
              caption="Traffic by model"
            />
          )}
          {tab === "gpus" && (
            <DataTable
              rows={report.data?.gpus}
              columns={gpuCols}
              rowKey={(r) => `${r.host}#${r.gpu_index}`}
              loading={report.isLoading}
              empty="No GPU telemetry in this period. Enable hardware monitoring under Model servers."
              searchText={(r) => `${r.host} ${r.uuid}`}
              initialSort={{ id: "util", desc: true }}
              caption="GPU utilisation"
            />
          )}
          {tab === "nodes" && (
            <DataTable
              rows={report.data?.nodes}
              columns={nodeCols}
              rowKey={(r) => r.host}
              loading={report.isLoading}
              empty="No host telemetry in this period. Enable hardware monitoring under Model servers."
              searchText={(r) => r.host}
              initialSort={{ id: "cpu", desc: true }}
              caption="Host utilisation"
            />
          )}
        </div>
      </Panel>
    </Page>
  );
}
