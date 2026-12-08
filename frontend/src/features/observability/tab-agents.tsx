import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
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
import type { AgentInsights, AgentRun, AgentStep, SpendRow } from "./types";

const ANOMALY: Record<string, string> = {
  loop: "loop",
  error_burst: "error burst",
  stuck: "stalled",
  cost_spike: "cost spike",
};
const usd = (n: number | null | undefined) => (n == null ? "—" : `$${n.toFixed(4)}`);
const int = (n: number | null | undefined) => (n == null ? "—" : n.toLocaleString());
const when = (iso: string | null) => (iso ? (parseUtc(iso)?.toLocaleString() ?? "—") : "—");

function runStatus(s: string): { health: Health; label: string } {
  if (s === "failed") return { health: "down", label: "Failed" };
  if (s === "active") return { health: "warn", label: "Active" };
  if (s === "completed") return { health: "ok", label: "Completed" };
  return { health: "unknown", label: s || "Unknown" };
}

function duration(r: AgentRun) {
  const a = parseUtc(r.first_ts)?.getTime();
  const b = r.status === "active" ? Date.now() : parseUtc(r.last_ts)?.getTime();
  if (!a || !b) return "—";
  const s = Math.max(0, Math.round((b - a) / 1000));
  return s < 120 ? `${s}s` : `${Math.round(s / 60)}m`;
}

export function AgentsTab() {
  const [hours, setHours] = useState<1 | 24>(24);
  const [agent, setAgent] = useState("");
  const [status, setStatus] = useState("");
  const [picked, setPicked] = useState<string | null>(null);
  const summary = useQuery(agentSummaryQuery(1));
  const insights = useQuery(agentInsightsQuery(hours));
  const runs = useQuery(agentRunsQuery(agent, status));
  const ins = insights.data as AgentInsights | undefined;
  const anomalies = new Map<string, { type: string; note?: string | null }[]>();
  for (const a of ins?.anomalies ?? [])
    anomalies.set(a.run_id, [...(anomalies.get(a.run_id) ?? []), a]);

  const runCols: Column<AgentRun>[] = [
    {
      id: "started",
      header: "Started",
      cell: (r) => <span className="readout text-caption">{when(r.first_ts)}</span>,
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      cell: (r) => <span className="readout">{duration(r)}</span>,
    },
    {
      id: "agent",
      header: "Agent",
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
      cell: (r) => {
        const st = runStatus(r.status);
        return <StatusBadge health={st.health} label={st.label} />;
      },
    },
    {
      id: "req",
      header: "Requests",
      align: "right",
      cell: (r) => <span className="readout">{int(r.requests)}</span>,
    },
    {
      id: "err",
      header: "Errors",
      align: "right",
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
        <Stat label={`Runs (${hours} h)`} value={ins?.leaderboards.totals.runs ?? "—"} />
        <Stat
          label={`Spend (${hours} h)`}
          value={usd(ins?.leaderboards.totals.cost_usd)}
          sub={ins ? `${usd(ins.leaderboards.totals.wasted_spend_usd)} on failed runs` : undefined}
        />
      </dl>

      <Panel>
        <PanelHeader
          title="Runs"
          description="Newest first. Filter by agent or status."
          actions={
            <div className="flex flex-wrap gap-2">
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
          rows={runs.data}
          columns={runCols}
          rowKey={(r) => r.run_id}
          loading={runs.isLoading}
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
            rows={ins?.leaderboards.tools}
            rowKey={(t) => `${t.kind}/${t.tool}`}
            columns={[
              {
                id: "tool",
                header: "Tool",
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
                cell: (t) => <span className="readout">{int(t.calls)}</span>,
              },
              {
                id: "share",
                header: "Share",
                align: "right",
                cell: (t) => <span className="readout">{fmtFixed(t.share_pct, 1)}%</span>,
              },
              {
                id: "success",
                header: "Success",
                align: "right",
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
                cell: (t) => (
                  <span className="readout">
                    {fmtMs(t.p50_ms)} / {fmtMs(t.p95_ms)}
                  </span>
                ),
              },
              {
                id: "err",
                header: "Top error",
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
          <SpendTable rows={ins?.leaderboards.spend_by_agent ?? []} />
        </Panel>
        <Panel>
          <PanelHeader
            title="Model reliability"
            description="Share of LLM calls that succeeded, per agent and model."
          />
          <DataTable
            caption="Model reliability"
            rows={ins?.leaderboards.model_reliability}
            rowKey={(r) => `${r.agent}/${r.model}`}
            columns={[
              { id: "agent", header: "Agent", cell: (r) => r.agent },
              {
                id: "model",
                header: "Model",
                cell: (r) => <span className="readout">{r.model}</span>,
              },
              {
                id: "calls",
                header: "LLM calls",
                align: "right",
                cell: (r) => <span className="readout">{int(r.llm_calls)}</span>,
              },
              {
                id: "ok",
                header: "Success",
                align: "right",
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
            columns={[
              {
                id: "agent",
                header: "Agent",
                cell: (a) => <span className="font-semibold">{a.agent}</span>,
              },
              {
                id: "runs",
                header: "Runs",
                align: "right",
                cell: (a) => <span className="readout">{int(a.runs_1h)}</span>,
              },
              {
                id: "err",
                header: "Errors",
                align: "right",
                cell: (a) => <span className="readout">{int(a.errors_1h)}</span>,
              },
              {
                id: "tok",
                header: "Tokens",
                align: "right",
                cell: (a) => <span className="readout">{int(a.tokens_1h)}</span>,
              },
              {
                id: "cost",
                header: "Cost",
                align: "right",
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
  return (
    <DataTable
      caption="Spend by agent"
      rows={rows}
      rowKey={(r) => r.key}
      columns={[
        { id: "key", header: "Agent", cell: (r) => <span className="font-semibold">{r.key}</span> },
        {
          id: "cost",
          header: "Cost",
          align: "right",
          cell: (r) => <span className="readout">{usd(r.cost_usd)}</span>,
        },
        {
          id: "runs",
          header: "Runs",
          align: "right",
          cell: (r) => <span className="readout">{int(r.runs)}</span>,
        },
        {
          id: "cpr",
          header: "$ / completed run",
          align: "right",
          cell: (r) => <span className="readout">{usd(r.cost_per_completed_run_usd)}</span>,
        },
        {
          id: "waste",
          header: "Wasted",
          align: "right",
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
  const steps: AgentStep[] = detail.data?.steps ?? [];
  const cmp = compare.data as Record<string, unknown> | undefined;
  return (
    <Panel>
      <PanelHeader
        title={`Run ${runId}`}
        description={
          detail.data ? `${detail.data.run.agent} · ${detail.data.run.status}` : "Loading"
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
      <div className="space-y-4 p-4">
        {cmp && <CompareLine cmp={cmp} />}
        {steps.length === 0 ? (
          <p className="text-sm text-ink-muted">
            {detail.isLoading ? "Loading steps." : "No steps were recorded for this run."}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[56rem] text-sm">
              <caption className="sr-only">Steps in run {runId}</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-2 [&>th]:py-2">
                  <th scope="col">#</th>
                  <th scope="col">Time</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Agent</th>
                  <th scope="col">Model or tool</th>
                  <th scope="col">Server</th>
                  <th scope="col">Status</th>
                  <th scope="col" className="text-right">
                    Duration
                  </th>
                  <th scope="col" className="text-right">
                    TTFT
                  </th>
                  <th scope="col" className="text-right">
                    Tokens in / out
                  </th>
                  <th scope="col">Error</th>
                </tr>
              </thead>
              <tbody>
                {steps.map((s) => (
                  <tr key={s.seq} className="border-t border-hairline [&>td]:px-2 [&>td]:py-2">
                    <td className="readout">{s.seq}</td>
                    <td className="readout text-caption">{when(s.ts)}</td>
                    <td>{s.kind}</td>
                    <td>{s.agent ?? "—"}</td>
                    <td className="readout">
                      {s.kind === "tool" || s.kind === "mcp" ? (s.tool ?? "—") : (s.model ?? "—")}
                    </td>
                    <td>{s.server ?? "—"}</td>
                    <td>{s.status ?? "—"}</td>
                    <td className="readout text-right">{fmtMs(s.dur_ms)}</td>
                    <td className="readout text-right">{fmtMs(s.ttft_ms)}</td>
                    <td className="readout text-right">
                      {int(s.tokens_in)} / {int(s.tokens_out)}
                    </td>
                    <td className="max-w-64 truncate text-caption text-down">{s.error ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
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
