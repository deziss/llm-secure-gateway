import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Checkbox, Select } from "@/components/ui/field";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { fmtMs, parseUtc } from "@/lib/format";
import {
  agentCompareQuery,
  agentInsightsQuery,
  agentRunQuery,
  agentRunsQuery,
  agentRunTimelineQuery,
  agentSummaryQuery,
  agentTraceHealthQuery,
} from "./api";
import { fmtFixed } from "./fmt";
import type {
  AgentAnomaly,
  AgentInsights,
  AgentRun,
  AgentRunTimeline,
  AgentStep,
  SpendRow,
  TimelineEvent,
  TimelineStep,
} from "./types";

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
  const traceHealth = useQuery(agentTraceHealthQuery);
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

      {traceHealth.data && (
        <div className="flex flex-wrap items-center gap-x-5 gap-y-1 rounded-panel border border-hairline bg-inset/40 px-4 py-2 text-caption text-ink-muted">
          <span className="font-medium text-ink">Trace pipeline</span>
          <span>
            Mode: <strong className="readout text-ink">{traceHealth.data.obs_mode}</strong>
          </span>
          <span>
            Queue:{" "}
            <strong className="readout text-ink">
              {traceHealth.data.queue_depth} / {traceHealth.data.max_queue}
            </strong>
          </span>
          <span>
            Flushed:{" "}
            <strong className="readout text-ink">
              {int(traceHealth.data.steps_flushed_total)}
            </strong>
          </span>
          <span>
            Dropped:{" "}
            <strong
              className={
                traceHealth.data.steps_dropped > 0 ? "readout text-down" : "readout text-ink"
              }
            >
              {int(traceHealth.data.steps_dropped)}
            </strong>
          </span>
          <span>
            Flush errors:{" "}
            <strong
              className={
                traceHealth.data.flush_errors > 0 ? "readout text-down" : "readout text-ink"
              }
            >
              {int(traceHealth.data.flush_errors)}
            </strong>
          </span>
          <span>
            Last flush:{" "}
            <strong className="readout text-ink">{when(traceHealth.data.last_flush_at)}</strong>
          </span>
          <span>
            Fallback keys:{" "}
            <strong className="readout text-ink">
              {traceHealth.data.fallback_keys_enabled
                ? `on (${traceHealth.data.fallback_window_min}m)`
                : "off"}
            </strong>
          </span>
        </div>
      )}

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

      {picked && (
        <RunDetail
          runId={picked}
          onClose={() => setPicked(null)}
          onSelectRun={(id) => setPicked(id)}
        />
      )}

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

interface KindBarStyle {
  bar: string;
  badge: string;
  label: string;
}

const ERROR_KIND_STYLE: KindBarStyle = {
  bar: "bg-down",
  badge: "bg-down-soft text-down",
  label: "Error",
};

const KIND_BAR: Record<string, KindBarStyle> = {
  llm: { bar: "bg-chart-1", badge: "bg-accent-soft text-accent-fg", label: "LLM" },
  mcp: { bar: "bg-info", badge: "bg-inset text-info", label: "MCP" },
  tool: { bar: "bg-chart-3", badge: "bg-ok-soft text-ok", label: "Tool" },
  db: { bar: "bg-chart-4", badge: "bg-inset text-ink", label: "DB" },
  compact: { bar: "bg-warn", badge: "bg-warn-soft text-warn", label: "Compact" },
  handoff: { bar: "bg-accent", badge: "bg-accent-soft text-accent-fg", label: "Handoff" },
  error: ERROR_KIND_STYLE,
  cache: { bar: "bg-chart-5", badge: "bg-inset text-ink-muted", label: "Cache" },
};

const EVENT_STYLE: Record<string, { label: string; cls: string }> = {
  handoff: {
    label: "Handoff",
    cls: "border-accent/40 bg-accent-soft text-accent-fg",
  },
  model_switch: {
    label: "Model switch",
    cls: "border-info/40 bg-inset text-info",
  },
  compaction: {
    label: "Compaction",
    cls: "border-warn/40 bg-warn-soft text-warn",
  },
  error: {
    label: "Error",
    cls: "border-down/40 bg-down-soft text-down",
  },
};

function kindStyle(kind: string, isError: boolean): KindBarStyle {
  if (isError) return ERROR_KIND_STYLE;
  return (
    KIND_BAR[kind] ?? {
      bar: "bg-chart-5",
      badge: "bg-inset text-ink-muted",
      label: kind.toUpperCase(),
    }
  );
}

function eventKey(ev: TimelineEvent, index: number): string {
  return `${ev.type}-${ev.seq ?? "run"}-${ev.offset_ms}-${index}`;
}

function ExecutionWaterfall({
  data,
  onSelectRun,
}: {
  data: AgentRunTimeline;
  onSelectRun: (runId: string) => void;
}) {
  const { summary, timeline, events, children } = data;
  const splitTotal =
    summary.llm_ms + summary.mcp_ms + summary.tool_ms + summary.db_ms + summary.other_ms;
  const spanMs = useMemo(
    () => Math.max(summary.total_duration_ms, ...timeline.map((s) => s.offset_ms + s.dur_ms), 1),
    [summary.total_duration_ms, timeline],
  );

  const splitSegments = [
    { key: "llm", label: "LLM", ms: summary.llm_ms, calls: summary.llm_calls, cls: "bg-chart-1" },
    { key: "mcp", label: "MCP", ms: summary.mcp_ms, calls: summary.mcp_calls, cls: "bg-info" },
    {
      key: "tool",
      label: "Tool",
      ms: summary.tool_ms,
      calls: summary.tool_calls,
      cls: "bg-chart-3",
    },
    { key: "db", label: "DB", ms: summary.db_ms, calls: null, cls: "bg-chart-4" },
    { key: "other", label: "Other", ms: summary.other_ms, calls: null, cls: "bg-chart-5" },
  ];

  return (
    <div className="space-y-4 border-b border-hairline px-4 py-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold text-ink">Execution Waterfall &amp; Timeline</h3>
          <p className="text-caption text-ink-muted">
            Step timing offsets, modality split, model switches, and sub-agent handoffs.
          </p>
        </div>
        {summary.models_used.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            {summary.models_used.map((m) => (
              <Badge key={m} tone="neutral" className="readout">
                {m}
              </Badge>
            ))}
          </div>
        )}
      </div>

      {/* Summary bar */}
      <div className="space-y-2.5 rounded-control border border-hairline bg-inset/60 p-3">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">Total duration</div>
            <div className="readout text-sm font-semibold text-ink">
              {fmtMs(summary.total_duration_ms)}
            </div>
          </div>
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">Steps</div>
            <div className="readout text-sm font-semibold text-ink">{int(summary.total_steps)}</div>
          </div>
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">Model switches</div>
            <div className="readout text-sm font-semibold text-ink">
              {int(summary.model_switches)}
            </div>
          </div>
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">
              Tokens in / out
            </div>
            <div className="readout text-sm font-semibold text-ink">
              {int(summary.tokens_in)} / {int(summary.tokens_out)}
            </div>
          </div>
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">Cost</div>
            <div className="readout text-sm font-semibold text-ok">{usd(summary.cost_usd)}</div>
          </div>
          <div>
            <div className="text-micro uppercase tracking-wider text-ink-faint">Errors</div>
            <div
              className={`readout text-sm font-semibold ${
                summary.errors > 0 ? "text-down" : "text-ink"
              }`}
            >
              {int(summary.errors)}
            </div>
          </div>
        </div>

        {/* Modality split bar */}
        <div className="space-y-1.5">
          <div className="flex h-2 w-full overflow-hidden rounded-full bg-cell">
            {splitTotal > 0 &&
              splitSegments.map((seg) =>
                seg.ms > 0 ? (
                  <div
                    key={seg.key}
                    className={seg.cls}
                    style={{ width: `${(seg.ms / splitTotal) * 100}%` }}
                    title={`${seg.label}: ${fmtMs(seg.ms)}`}
                  />
                ) : null,
              )}
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-caption text-ink-muted">
            {splitSegments
              .filter((seg) => seg.key !== "other" || seg.ms > 0)
              .map((seg) => (
                <span key={seg.key} className="inline-flex items-center gap-1.5">
                  <span className={`inline-block size-2 rounded-full ${seg.cls}`} aria-hidden />
                  <span>{seg.label}</span>
                  <span className="readout font-medium text-ink">{fmtMs(seg.ms)}</span>
                  {seg.calls != null && seg.calls > 0 && (
                    <span className="readout text-ink-faint">({seg.calls})</span>
                  )}
                </span>
              ))}
          </div>
        </div>
      </div>

      {/* Milestone event chips */}
      {events.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="mr-1 text-caption font-medium text-ink-muted">Milestones:</span>
          {events.map((ev, idx) => {
            const st = EVENT_STYLE[ev.type] ?? {
              label: ev.type,
              cls: "border-hairline bg-inset text-ink-muted",
            };
            return (
              <span
                key={eventKey(ev, idx)}
                title={ev.error ?? ev.detail ?? undefined}
                className={`inline-flex max-w-full items-center gap-1.5 rounded-control border px-2 py-0.5 text-caption ${st.cls}`}
              >
                <span className="font-semibold">{st.label}</span>
                <span className="readout text-micro opacity-80">+{fmtMs(ev.offset_ms)}</span>
                {ev.detail && <span className="readout truncate max-w-60">{ev.detail}</span>}
              </span>
            );
          })}
        </div>
      )}

      {/* Gantt waterfall */}
      {timeline.length > 0 ? (
        <div className="space-y-1.5">
          <div className="flex items-center gap-3 text-micro text-ink-faint">
            <div className="w-56 shrink-0 sm:w-64">Step / Target</div>
            <div className="flex flex-1 items-center justify-between">
              <span className="readout">0 ms</span>
              <span className="readout hidden sm:inline">{fmtMs(spanMs / 2)}</span>
              <span className="readout">{fmtMs(spanMs)}</span>
            </div>
            <div className="w-24 shrink-0 text-right">Duration</div>
          </div>

          <div className="divide-y divide-hairline rounded-control border border-hairline bg-base/40">
            {timeline.map((step: TimelineStep) => {
              const isErr = step.status === "error" || step.kind === "error";
              const st = kindStyle(step.kind, isErr);
              const leftPct = Math.min(98.5, Math.max(0, (step.offset_ms / spanMs) * 100));
              const rawWidthPct = (step.dur_ms / spanMs) * 100;
              const widthPct = Math.min(100 - leftPct, Math.max(1.5, rawWidthPct));
              const target =
                step.kind === "tool" || step.kind === "mcp"
                  ? (step.tool ?? step.model)
                  : (step.model ?? step.tool ?? "—");

              return (
                <div key={`${step.seq}-${step.ts ?? ""}`} className="px-2.5 py-2">
                  <div className="flex items-center gap-3">
                    <div className="flex w-56 shrink-0 items-center gap-1.5 overflow-hidden sm:w-64">
                      <span className="readout w-6 shrink-0 text-caption text-ink-faint">
                        #{step.seq}
                      </span>
                      <span
                        className={`shrink-0 rounded-control px-1.5 py-0.5 text-micro font-semibold ${st.badge}`}
                      >
                        {st.label}
                      </span>
                      <span className="readout truncate text-caption text-ink" title={target}>
                        {target}
                      </span>
                    </div>

                    <div className="relative h-5 flex-1 overflow-hidden rounded-control bg-inset">
                      <div
                        className={`absolute top-1 bottom-1 rounded-[2px] ${st.bar}`}
                        style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                        title={`#${step.seq} ${step.kind} · offset +${fmtMs(step.offset_ms)} · dur ${fmtMs(step.dur_ms)} (${step.pct_of_total}%)`}
                      />
                    </div>

                    <div className="w-24 shrink-0 text-right">
                      <span className="readout text-caption font-medium text-ink">
                        {fmtMs(step.dur_ms)}
                      </span>
                      <span className="readout ml-1 text-micro text-ink-faint">
                        {step.pct_of_total.toFixed(0)}%
                      </span>
                    </div>
                  </div>

                  {(step.model_switched_from || step.error) && (
                    <div className="mt-1 flex flex-wrap items-center gap-2 pl-7">
                      {step.model_switched_from && (
                        <Badge tone="accent" className="readout">
                          {step.model_switched_from} → {step.model}
                        </Badge>
                      )}
                      {step.error && (
                        <span
                          className="readout truncate text-caption text-down"
                          title={step.error}
                        >
                          {step.error}
                        </span>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <p className="text-caption text-ink-muted">No timeline spans recorded for this run.</p>
      )}

      {/* Child sub-agent runs */}
      {children.length > 0 && (
        <div className="space-y-2">
          <h4 className="text-caption font-semibold text-ink">
            Child sub-agent runs ({children.length})
          </h4>
          <div className="flex flex-wrap gap-2">
            {children.map((child) => {
              const st = runStatus(child.status);
              return (
                <button
                  key={child.run_id}
                  type="button"
                  onClick={() => onSelectRun(child.run_id)}
                  className="flex flex-wrap items-center gap-2 rounded-control border border-hairline bg-inset px-2.5 py-1.5 text-left text-caption transition-colors hover:border-accent hover:bg-raised"
                >
                  <span className="font-semibold text-ink">{child.agent}</span>
                  <span className="readout text-ink-muted">{child.run_id}</span>
                  <StatusBadge health={st.health} label={st.label} />
                  <span className="readout text-ink-muted">{fmtMs(child.duration_ms)}</span>
                  <span className="readout text-ok">{usd(child.cost_usd)}</span>
                  {child.errors > 0 && (
                    <span className="readout font-semibold text-down">{child.errors} err</span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

function RunDetail({
  runId,
  onClose,
  onSelectRun,
}: {
  runId: string;
  onClose: () => void;
  onSelectRun: (runId: string) => void;
}) {
  const detail = useQuery(agentRunQuery(runId));
  const timeline = useQuery(agentRunTimelineQuery(runId));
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
      {timeline.isLoading ? (
        <div className="space-y-2 border-b border-hairline p-4">
          <Skeleton className="h-16" />
          <Skeleton className="h-24" />
        </div>
      ) : timeline.isError ? (
        <div className="border-b border-hairline px-4 py-2.5 text-caption text-ink-muted">
          Couldn&apos;t load execution timeline.
        </div>
      ) : timeline.data ? (
        <ExecutionWaterfall data={timeline.data} onSelectRun={onSelectRun} />
      ) : null}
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
