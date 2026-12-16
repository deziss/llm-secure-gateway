import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Checkbox, Select } from "@/components/ui/field";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { type Health, StatusBadge } from "@/components/ui/status";
import { fmtMs, parseUtc } from "@/lib/format";
import {
  agentCompareQuery,
  agentInsightsQuery,
  agentRunQuery,
  agentRunsQuery,
  agentSummaryQuery,
} from "./api";
import { fmtFixed } from "./fmt";
import type { AgentAnomaly, AgentInsights, AgentRun, AgentStep, SpendRow } from "./types";

const ANOMALY: Record<string, string> = {
  loop: "loop",
  error_burst: "error burst",
  stuck: "stalled",
  cost_spike: "cost spike",
};
const usd = (n: number | null | undefined) =>
  typeof n === "number" && Number.isFinite(n) ? `$${n.toFixed(4)}` : "—";
const int = (n: number | null | undefined) =>
  typeof n === "number" && Number.isFinite(n) ? n.toLocaleString() : "—";
const when = (iso: string | null | undefined) =>
  iso ? (parseUtc(iso)?.toLocaleString() ?? "—") : "—";

export function anomalyMapFrom(raw: AgentInsights["anomalies"]): Map<string, AgentAnomaly[]> {
  const out = new Map<string, AgentAnomaly[]>();
  if (!raw) return out;
  if (Array.isArray(raw)) {
    for (const a of raw) {
      if (!a || typeof a !== "object" || !a.run_id) continue;
      out.set(a.run_id, [...(out.get(a.run_id) ?? []), a]);
    }
    return out;
  }
  if (typeof raw === "object") {
    for (const [runId, list] of Object.entries(raw)) {
      if (Array.isArray(list) && list.length > 0) {
        out.set(runId, list);
      }
    }
  }
  return out;
}

function runStatus(s: string): { health: Health; label: string } {
  if (s === "failed") return { health: "down", label: "Failed" };
  if (s === "active") return { health: "warn", label: "Active" };
  if (s === "completed") return { health: "ok", label: "Completed" };
  return { health: "unknown", label: s || "Unknown" };
}

function durationMs(r: AgentRun): number | null {
  const a = parseUtc(r.first_ts)?.getTime();
  const b = r.status === "active" ? Date.now() : parseUtc(r.last_ts)?.getTime();
  if (!a || !b) return null;
  return Math.max(0, b - a);
}

function duration(r: AgentRun) {
  const ms = durationMs(r);
  if (ms == null) return "—";
  const s = Math.round(ms / 1000);
  return s < 120 ? `${s}s` : `${Math.round(s / 60)}m`;
}

/** Step errors read "<class>: <upstream message>" (class is a snake_case token). */
function splitStepError(error: string | null | undefined): { cls: string; msg: string | null } {
  if (!error) return { cls: "", msg: null };
  const i = error.indexOf(": ");
  if (i > 0 && /^[a-z][a-z0-9_]*$/.test(error.slice(0, i))) {
    return { cls: error.slice(0, i), msg: error.slice(i + 2) };
  }
  return { cls: error, msg: null };
}

/** Class always visible; the upstream message is truncated and expands on click. */
function StepErrorCell({ error }: { error: string | null }) {
  const [open, setOpen] = useState(false);
  if (!error) return <span className="text-caption text-ink-muted">—</span>;
  const { cls, msg } = splitStepError(error);
  if (!msg) {
    return (
      <span className="block max-w-64 truncate text-caption text-down" title={error}>
        {cls}
      </span>
    );
  }
  return (
    <button
      type="button"
      title={error}
      aria-expanded={open}
      onClick={() => setOpen((v) => !v)}
      className="block max-w-96 text-left"
    >
      <span className="block text-caption font-semibold text-down">{cls}</span>
      <span
        className={`block text-caption text-ink-muted ${open ? "whitespace-pre-wrap break-words" : "truncate"}`}
      >
        {msg}
      </span>
    </button>
  );
}

function isStepError(s: AgentStep): boolean {
  if (s.error) return true;
  if (!s.status) return false;
  if (s.status === "error" || s.status === "failed") return true;
  const code = Number(s.status);
  return Number.isFinite(code) && code >= 400;
}

export function AgentsTab() {
  const [hours, setHours] = useState<1 | 24>(24);
  const [agent, setAgent] = useState("");
  const [status, setStatus] = useState("");
  const [flaggedOnly, setFlaggedOnly] = useState(false);
  const [toolKind, setToolKind] = useState("all");
  const [failuresOnly, setFailuresOnly] = useState(false);
  const [picked, setPicked] = useState<string | null>(null);
  const summary = useQuery(agentSummaryQuery(1));
  const insights = useQuery(agentInsightsQuery(hours));
  const runs = useQuery(agentRunsQuery(agent, status));
  const ins = insights.data as AgentInsights | undefined;
  const anomalies = useMemo(() => anomalyMapFrom(ins?.anomalies), [ins?.anomalies]);

  const visibleRuns = useMemo(() => {
    if (!runs.data) return undefined;
    if (!flaggedOnly) return runs.data;
    return runs.data.filter((r) => r.errors > 0 || (anomalies.get(r.run_id)?.length ?? 0) > 0);
  }, [runs.data, flaggedOnly, anomalies]);

  const toolKinds = useMemo(() => {
    const set = new Set<string>();
    for (const t of ins?.leaderboards?.tools ?? []) {
      if (t.kind) set.add(t.kind);
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [ins?.leaderboards?.tools]);

  const filteredTools = useMemo(() => {
    const list = ins?.leaderboards?.tools;
    if (!list) return undefined;
    if (toolKind === "all") return list;
    return list.filter((t) => t.kind === toolKind);
  }, [ins?.leaderboards?.tools, toolKind]);

  const filteredReliability = useMemo(() => {
    const list = ins?.leaderboards?.model_reliability;
    if (!list) return undefined;
    if (!failuresOnly) return list;
    return list.filter(
      (r) => r.runs_with_failure > 0 || (r.success_rate != null && r.success_rate < 1),
    );
  }, [ins?.leaderboards?.model_reliability, failuresOnly]);

  const runCols: Column<AgentRun>[] = [
    {
      id: "started",
      header: "Started",
      sortValue: (r) => parseUtc(r.first_ts)?.getTime() ?? null,
      cell: (r) => <span className="readout text-caption">{when(r.first_ts)}</span>,
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      sortValue: (r) => durationMs(r),
      cell: (r) => <span className="readout">{duration(r)}</span>,
    },
    {
      id: "agent",
      header: "Agent",
      sortValue: (r) => r.agent,
      cell: (r) => (
        <>
          {r.parent_agent && (
            <span className="text-caption text-ink-muted">{r.parent_agent} → </span>
          )}
          <span className="font-semibold">{r.agent}</span>
        </>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (r) => r.status,
      cell: (r) => {
        const st = runStatus(r.status);
        return <StatusBadge health={st.health} label={st.label} />;
      },
    },
    {
      id: "req",
      header: "Requests",
      align: "right",
      sortValue: (r) => r.requests,
      cell: (r) => <span className="readout">{int(r.requests)}</span>,
    },
    {
      id: "err",
      header: "Errors",
      align: "right",
      sortValue: (r) => r.errors,
      cell: (r) => (
        <span className={r.errors > 0 ? "readout font-semibold text-down" : "readout"}>
          {int(r.errors)}
        </span>
      ),
    },
    {
      id: "tok",
      header: "Tokens in / out",
      align: "right",
      sortValue: (r) => r.tokens_in + r.tokens_out,
      cell: (r) => (
        <span className="readout">
          {int(r.tokens_in)} / {int(r.tokens_out)}
        </span>
      ),
    },
    {
      id: "cost",
      header: "Cost",
      align: "right",
      sortValue: (r) => r.cost_usd,
      cell: (r) => (
        <div className="flex flex-col items-end gap-1">
          <span className="readout text-ok">{usd(r.cost_usd)}</span>
          <AnomalyChips flags={anomalies.get(r.run_id) ?? []} />
        </div>
      ),
    },
  ];

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-ink-muted">
          Agent runs, tool calls and spend. Click a run to see its steps.
        </p>
        <Segmented
          label="Insights window"
          value={String(hours) as "1" | "24"}
          options={[
            { value: "1", label: "1 h" },
            { value: "24", label: "24 h" },
          ]}
          onChange={(v) => setHours(v === "1" ? 1 : 24)}
        />
      </div>

      <dl className="grid grid-cols-2 gap-4 md:grid-cols-4">
        <Stat label="Active runs" value={summary.data?.active_runs ?? "—"} />
        <Stat label="Runs (1 h)" value={summary.data?.runs_1h ?? "—"} />
        <Stat label={`Runs (${hours} h)`} value={ins?.leaderboards?.totals?.runs ?? "—"} />
        <Stat
          label={`Spend (${hours} h)`}
          value={usd(ins?.leaderboards?.totals?.cost_usd)}
          sub={
            ins?.leaderboards?.totals
              ? `${usd(ins.leaderboards.totals.wasted_spend_usd)} on failed runs`
              : undefined
          }
        />
      </dl>

      <Panel>
        <PanelHeader
          title="Runs"
          description="Newest first. Filter by agent or status."
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <Checkbox
                label="Flagged only"
                title="Anomalies or errors"
                checked={flaggedOnly}
                onChange={(e) => setFlaggedOnly(e.target.checked)}
              />
              <Select
                aria-label="Agent"
                className="w-44"
                value={agent}
                onChange={(e) => setAgent(e.target.value)}
              >
                <option value="">All agents</option>
                {(summary.data?.agents ?? []).map((a) => (
                  <option key={a.agent} value={a.agent}>
                    {a.agent}
                  </option>
                ))}
              </Select>
              <Select
                aria-label="Status"
                className="w-36"
                value={status}
                onChange={(e) => setStatus(e.target.value)}
              >
                <option value="">Any status</option>
                <option value="active">Active</option>
                <option value="completed">Completed</option>
                <option value="failed">Failed</option>
              </Select>
            </div>
          }
        />
        <DataTable<AgentRun>
          caption="Agent runs"
          rows={visibleRuns}
          columns={runCols}
          rowKey={(r) => r.run_id}
          loading={runs.isLoading}
          searchLabel="Filter runs"
          searchText={(r) => {
            const flags = anomalies.get(r.run_id) ?? [];
            const flagText = flags
              .map((f) => `${f.type} ${ANOMALY[f.type] ?? ""} ${f.note ?? ""}`)
              .join(" ");
            return `${r.run_id} ${r.agent} ${r.parent_agent ?? ""} ${flagText}`;
          }}
          onRowClick={(r) => setPicked(r.run_id)}
          empty={
            <EmptyState title="No runs in this filter">
              Runs appear here when agents call the gateway.
            </EmptyState>
          }
        />
      </Panel>

      {picked && <RunDetail runId={picked} onClose={() => setPicked(null)} />}

      <div className="grid gap-4 xl:grid-cols-2">
        <Panel>
          <PanelHeader title="Tool leaderboard" description={`Calls in the last ${hours} h.`} />
          <DataTable
            caption="Tool leaderboard"
            rows={filteredTools}
            rowKey={(t) => `${t.kind}/${t.tool}`}
            searchLabel="Filter tools"
            searchText={(t) => `${t.tool} ${t.kind} ${t.top_error ?? ""}`}
            toolbar={
              <Select
                aria-label="Kind"
                className="w-36"
                value={toolKind}
                onChange={(e) => setToolKind(e.target.value)}
              >
                <option value="all">All kinds</option>
                {toolKinds.map((k) => (
                  <option key={k} value={k}>
                    {k}
                  </option>
                ))}
              </Select>
            }
            columns={[
              {
                id: "tool",
                header: "Tool",
                sortValue: (t) => t.tool,
                cell: (t) => (
                  <>
                    <span className="readout font-semibold">{t.tool}</span>
                    <span className="ml-2 text-caption text-ink-muted">{t.kind}</span>
                  </>
                ),
              },
              {
                id: "calls",
                header: "Calls",
                align: "right",
                sortValue: (t) => t.calls,
                cell: (t) => <span className="readout">{int(t.calls)}</span>,
              },
              {
                id: "share",
                header: "Share",
                align: "right",
                sortValue: (t) => t.share_pct,
                cell: (t) => <span className="readout">{fmtFixed(t.share_pct, 1)}%</span>,
              },
              {
                id: "success",
                header: "Success",
                align: "right",
                sortValue: (t) => t.success_rate ?? null,
                cell: (t) => (
                  <span className="readout">
                    {t.success_rate == null ? "—" : `${(t.success_rate * 100).toFixed(1)}%`}
                  </span>
                ),
              },
              {
                id: "lat",
                header: "p50 / p95",
                align: "right",
                sortValue: (t) => t.p50_ms ?? t.p95_ms ?? null,
                cell: (t) => (
                  <span className="readout">
                    {fmtMs(t.p50_ms)} / {fmtMs(t.p95_ms)}
                  </span>
                ),
              },
              {
                id: "err",
                header: "Top error",
                sortValue: (t) => t.top_error ?? "",
                className: "hidden lg:table-cell",
                cell: (t) => <span className="text-caption text-down">{t.top_error ?? "—"}</span>,
              },
            ]}
            empty={
              <EmptyState title="No tool calls yet">
                Tool calls appear once an agent uses a tool.
              </EmptyState>
            }
          />
        </Panel>
        <Panel>
          <PanelHeader title="Spend by agent" description={`Last ${hours} h.`} />
          <SpendTable rows={ins?.leaderboards?.spend_by_agent ?? []} />
        </Panel>
        <Panel>
          <PanelHeader
            title="Model reliability"
            description="Share of LLM calls that succeeded, per agent and model."
          />
          <DataTable
            caption="Model reliability"
            rows={filteredReliability}
            rowKey={(r) => `${r.agent}/${r.model}`}
            searchLabel="Filter models"
            searchText={(r) => `${r.agent} ${r.model}`}
            toolbar={
              <Checkbox
                label="Has failures"
                checked={failuresOnly}
                onChange={(e) => setFailuresOnly(e.target.checked)}
              />
            }
            columns={[
              { id: "agent", header: "Agent", sortValue: (r) => r.agent, cell: (r) => r.agent },
              {
                id: "model",
                header: "Model",
                sortValue: (r) => r.model,
                cell: (r) => <span className="readout">{r.model}</span>,
              },
              {
                id: "calls",
                header: "LLM calls",
                align: "right",
                sortValue: (r) => r.llm_calls,
                cell: (r) => <span className="readout">{int(r.llm_calls)}</span>,
              },
              {
                id: "ok",
                header: "Success",
                align: "right",
                sortValue: (r) => r.success_rate ?? null,
                cell: (r) => (
                  <span
                    className={
                      r.success_rate != null && r.success_rate < 0.9
                        ? "readout font-semibold text-down"
                        : "readout"
                    }
                  >
                    {r.success_rate == null ? "—" : `${(r.success_rate * 100).toFixed(1)}%`}
                  </span>
                ),
              },
              {
                id: "fail",
                header: "Runs with failure",
                align: "right",
                sortValue: (r) => r.runs_with_failure,
                cell: (r) => <span className="readout">{int(r.runs_with_failure)}</span>,
              },
            ]}
            empty={
              <EmptyState title="No LLM calls yet">
                Reliability appears once agents make model calls.
              </EmptyState>
            }
          />
        </Panel>
        <Panel>
          <PanelHeader
            title="Agents (last hour)"
            description="Runs, errors, tokens and cost per agent."
          />
          <DataTable
            caption="Agents in the last hour"
            rows={summary.data?.agents}
            rowKey={(a) => a.agent}
            searchLabel="Filter agents"
            searchText={(a) => a.agent}
            columns={[
              {
                id: "agent",
                header: "Agent",
                sortValue: (a) => a.agent,
                cell: (a) => <span className="font-semibold">{a.agent}</span>,
              },
              {
                id: "runs",
                header: "Runs",
                align: "right",
                sortValue: (a) => a.runs_1h,
                cell: (a) => <span className="readout">{int(a.runs_1h)}</span>,
              },
              {
                id: "err",
                header: "Errors",
                align: "right",
                sortValue: (a) => a.errors_1h,
                cell: (a) => <span className="readout">{int(a.errors_1h)}</span>,
              },
              {
                id: "tok",
                header: "Tokens",
                align: "right",
                sortValue: (a) => a.tokens_1h,
                cell: (a) => <span className="readout">{int(a.tokens_1h)}</span>,
              },
              {
                id: "cost",
                header: "Cost",
                align: "right",
                sortValue: (a) => a.cost_1h_usd,
                cell: (a) => <span className="readout">{usd(a.cost_1h_usd)}</span>,
              },
            ]}
            empty={<EmptyState title="No agent activity in the last hour" />}
          />
        </Panel>
      </div>
    </div>
  );
}

function AnomalyChips({ flags }: { flags: { type: string; note?: string | null }[] }) {
  return (
    <span className="flex flex-wrap justify-end gap-1">
      {flags.slice(0, 3).map((a) => (
        <span
          key={`${a.type}-${a.note ?? ""}`}
          title={a.note ?? undefined}
          className="rounded-control border border-warn/25 bg-warn-soft px-1.5 py-0.5 text-micro font-semibold text-warn"
        >
          {ANOMALY[a.type] ?? a.type}
        </span>
      ))}
    </span>
  );
}

function SpendTable({ rows }: { rows: SpendRow[] }) {
  const [wastedOnly, setWastedOnly] = useState(false);
  const filtered = useMemo(
    () => (wastedOnly ? rows.filter((r) => (r.wasted_spend_usd ?? 0) > 0) : rows),
    [rows, wastedOnly],
  );
  return (
    <DataTable
      caption="Spend by agent"
      rows={filtered}
      rowKey={(r) => r.key}
      searchLabel="Filter agents"
      searchText={(r) => r.key}
      toolbar={
        <Checkbox
          label="Has wasted spend"
          checked={wastedOnly}
          onChange={(e) => setWastedOnly(e.target.checked)}
        />
      }
      columns={[
        {
          id: "key",
          header: "Agent",
          sortValue: (r) => r.key,
          cell: (r) => <span className="font-semibold">{r.key}</span>,
        },
        {
          id: "cost",
          header: "Cost",
          align: "right",
          sortValue: (r) => r.cost_usd,
          cell: (r) => <span className="readout">{usd(r.cost_usd)}</span>,
        },
        {
          id: "runs",
          header: "Runs",
          align: "right",
          sortValue: (r) => r.runs,
          cell: (r) => <span className="readout">{int(r.runs)}</span>,
        },
        {
          id: "cpr",
          header: "$ / completed run",
          align: "right",
          sortValue: (r) => r.cost_per_completed_run_usd ?? null,
          cell: (r) => <span className="readout">{usd(r.cost_per_completed_run_usd)}</span>,
        },
        {
          id: "waste",
          header: "Wasted",
          align: "right",
          sortValue: (r) => r.wasted_spend_usd ?? 0,
          cell: (r) => <span className="readout text-down">{usd(r.wasted_spend_usd)}</span>,
        },
      ]}
      empty={<EmptyState title="No spend yet" />}
    />
  );
}

function RunDetail({ runId, onClose }: { runId: string; onClose: () => void }) {
  const detail = useQuery(agentRunQuery(runId));
  const compare = useQuery(agentCompareQuery(runId));
  const [stepKind, setStepKind] = useState("all");
  const [errorsOnly, setErrorsOnly] = useState(false);
  const steps: AgentStep[] = detail.data?.steps ?? [];
  const cmp = compare.data as Record<string, unknown> | undefined;

  const kinds = useMemo(() => {
    const set = new Set<string>();
    for (const s of steps) {
      if (s.kind) set.add(s.kind);
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [steps]);

  const filteredSteps = useMemo(() => {
    if (!detail.data) return undefined;
    return steps.filter((s) => {
      if (stepKind !== "all" && s.kind !== stepKind) return false;
      if (errorsOnly && !isStepError(s)) return false;
      return true;
    });
  }, [detail.data, steps, stepKind, errorsOnly]);

  const stepCols: Column<AgentStep>[] = [
    {
      id: "seq",
      header: "#",
      sortValue: (s) => s.seq,
      cell: (s) => <span className="readout">{s.seq}</span>,
    },
    {
      id: "ts",
      header: "Time",
      sortValue: (s) => parseUtc(s.ts)?.getTime() ?? null,
      cell: (s) => <span className="readout text-caption">{when(s.ts)}</span>,
    },
    {
      id: "kind",
      header: "Kind",
      sortValue: (s) => s.kind,
      cell: (s) => s.kind,
    },
    {
      id: "agent",
      header: "Agent",
      sortValue: (s) => s.agent ?? "",
      cell: (s) => s.agent ?? "—",
    },
    {
      id: "target",
      header: "Model or tool",
      sortValue: (s) => (s.kind === "tool" || s.kind === "mcp" ? (s.tool ?? "") : (s.model ?? "")),
      cell: (s) => (
        <span className="readout">
          {s.kind === "tool" || s.kind === "mcp" ? (s.tool ?? "—") : (s.model ?? "—")}
        </span>
      ),
    },
    {
      id: "server",
      header: "Server",
      sortValue: (s) => s.server ?? "",
      cell: (s) => s.server ?? "—",
    },
    {
      id: "status",
      header: "Status",
      sortValue: (s) => s.status ?? "",
      cell: (s) => s.status ?? "—",
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      sortValue: (s) => s.dur_ms ?? null,
      cell: (s) => <span className="readout">{fmtMs(s.dur_ms)}</span>,
    },
    {
      id: "ttft",
      header: "TTFT",
      align: "right",
      sortValue: (s) => s.ttft_ms ?? null,
      cell: (s) => <span className="readout">{fmtMs(s.ttft_ms)}</span>,
    },
    {
      id: "tokens",
      header: "Tokens in / out",
      align: "right",
      sortValue: (s) => (s.tokens_in ?? 0) + (s.tokens_out ?? 0),
      cell: (s) => (
        <span className="readout">
          {int(s.tokens_in)} / {int(s.tokens_out)}
        </span>
      ),
    },
    {
      id: "error",
      header: "Error",
      sortValue: (s) => s.error ?? "",
      cell: (s) => <StepErrorCell error={s.error ?? null} />,
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title={`Run ${runId}`}
        description={
          detail.data?.run ? `${detail.data.run.agent} · ${detail.data.run.status}` : "Loading"
        }
        actions={
          <button
            type="button"
            className="text-caption font-semibold text-ink-muted hover:text-ink"
            onClick={onClose}
          >
            Close
          </button>
        }
      />
      {cmp && (
        <div className="border-b border-hairline px-4 py-2.5">
          <CompareLine cmp={cmp} />
        </div>
      )}
      <DataTable<AgentStep>
        caption={`Steps in run ${runId}`}
        compact
        pageSize={25}
        rows={filteredSteps}
        columns={stepCols}
        rowKey={(s) => String(s.seq)}
        loading={detail.isLoading}
        searchLabel="Filter steps"
        searchText={(s) =>
          `${s.model ?? ""} ${s.tool ?? ""} ${s.agent ?? ""} ${s.server ?? ""} ${s.error ?? ""}`
        }
        toolbar={
          <>
            <Select
              aria-label="Kind"
              className="w-36"
              value={stepKind}
              onChange={(e) => setStepKind(e.target.value)}
            >
              <option value="all">All kinds</option>
              {kinds.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </Select>
            <Checkbox
              label="Errors only"
              checked={errorsOnly}
              onChange={(e) => setErrorsOnly(e.target.checked)}
            />
          </>
        }
        empty={
          <EmptyState title="No steps recorded">No steps were recorded for this run.</EmptyState>
        }
      />
    </Panel>
  );
}

/** Ratios against the agent's trailing baseline. Shape: { duration|cost|tokens: { comparable, ratio?, baseline_p50?, n } }. */
function CompareLine({ cmp }: { cmp: Record<string, unknown> }) {
  const parts = (["duration", "cost", "tokens"] as const).map((k) => {
    const v = cmp[k] as { comparable?: boolean; ratio?: number; n?: number } | undefined;
    if (!v) return `${k}: —`;
    if (!v.comparable) return `${k}: not enough history (${v.n ?? 0} runs)`;
    return `${k}: ${v.ratio}× the baseline (${v.n} runs)`;
  });
  return (
    <p className="text-caption text-ink-muted">
      Against this agent's baseline: {parts.join(" · ")}
    </p>
  );
}
