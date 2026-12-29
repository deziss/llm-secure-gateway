import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Pencil, PlugZap, Plus, Power, RefreshCw, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { StatusBadge } from "@/components/ui/status";
import { api } from "@/lib/api";
import { fmtAge, parseUtc } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { RuleDialog, RuleTools, useRuleActions } from "./alerts-admin";
import {
  alertRulesQuery,
  alertSummaryQuery,
  com0Query,
  incidentsQuery,
  portAccessQuery,
} from "./api";
import { Com0Panel, InboxPanel } from "./com0-admin";
import { severityHealth, sortIncidents } from "./logic";
import type {
  AlertRule,
  Incident,
  PortAccessTrace,
  PortHost,
  PortPeer,
  PortReport,
  UnattributedGpuLoad,
} from "./types";

const when = (iso: string | null) => (iso ? (parseUtc(iso)?.toLocaleString() ?? "—") : "—");

function durSortValue(i: Incident): number | null {
  const start = parseUtc(i.started_at)?.getTime();
  const end = i.resolved_at ? parseUtc(i.resolved_at)?.getTime() : Date.now();
  if (!start || !end) return null;
  return Math.max(0, end - start);
}

function duration(i: Incident) {
  const ms = durSortValue(i);
  if (ms == null) return "—";
  const s = Math.round(ms / 1000);
  return s < 120 ? `${s}s` : s < 7200 ? `${Math.round(s / 60)}m` : `${Math.round(s / 3600)}h`;
}

export function AlertsTab() {
  const summary = useQuery(alertSummaryQuery);
  const firing = useQuery(incidentsQuery("firing"));
  const resolved = useQuery(incidentsQuery("resolved"));
  const rules = useQuery(alertRulesQuery);
  const com0 = useQuery(com0Query);
  const ruleActions = useRuleActions();
  const [editing, setEditing] = useState<AlertRule | "new" | null>(null);
  const [severity, setSeverity] = useState("all");
  const [resolvedSeverity, setResolvedSeverity] = useState("all");
  const [ruleSeverity, setRuleSeverity] = useState("all");
  const [ruleState, setRuleState] = useState<"all" | "enabled" | "disabled">("all");
  const ack = useApiMutation(
    (id: number) => api(`/admin/alerts/incidents/${id}/ack`, { method: "POST", body: {} }),
    {
      success: "Incident acknowledged",
      invalidate: [
        ["alerts", "incidents", "firing"],
        ["alerts", "summary"],
      ],
    },
  );
  const active = useMemo(
    () =>
      sortIncidents(
        (firing.data ?? []).filter((i) => severity === "all" || i.severity === severity),
      ),
    [firing.data, severity],
  );

  const resolvedRows = useMemo(
    () =>
      resolved.data?.filter((i) => resolvedSeverity === "all" || i.severity === resolvedSeverity),
    [resolved.data, resolvedSeverity],
  );

  const filteredRules = useMemo(
    () =>
      rules.data?.filter(
        (r) =>
          (ruleSeverity === "all" || r.severity === ruleSeverity) &&
          (ruleState === "all" || (ruleState === "enabled" ? r.enabled : !r.enabled)),
      ),
    [rules.data, ruleSeverity, ruleState],
  );

  const incidentCols = (acked: boolean): Column<Incident>[] => [
    {
      id: "sev",
      header: "Severity",
      sortValue: (i) => i.severity,
      cell: (i) => <StatusBadge health={severityHealth(i.severity)} label={i.severity} />,
    },
    {
      id: "rule",
      header: "Rule",
      sortValue: (i) => i.rule_name,
      cell: (i) => (
        <>
          <p className="font-semibold text-ink">{i.rule_name}</p>
          <p className="text-caption text-ink-muted">{i.summary ?? i.metric}</p>
        </>
      ),
    },
    {
      id: "target",
      header: "Target",
      className: "hidden md:table-cell",
      sortValue: (i) => i.target ?? "",
      cell: (i) => <span className="readout">{i.target ?? "—"}</span>,
    },
    {
      id: "value",
      header: "Value",
      align: "right",
      sortValue: (i) => i.value,
      cell: (i) => <span className="readout">{i.value ?? "—"}</span>,
    },
    {
      id: "started",
      header: acked ? "Resolved" : "Started",
      sortValue: (i) => (acked ? i.resolved_at : i.started_at) ?? "",
      cell: (i) => (
        <span className="text-caption">{acked ? when(i.resolved_at) : when(i.started_at)}</span>
      ),
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      sortValue: durSortValue,
      cell: (i) => <span className="readout">{duration(i)}</span>,
    },
    ...(acked
      ? []
      : [
          {
            id: "ack",
            header: "Ack",
            align: "right" as const,
            sortValue: (i: Incident) => i.ack_by ?? (i.ack_at ? "1" : ""),
            cell: (i: Incident) =>
              i.ack_by ? (
                <span className="text-caption text-ink-muted">by {i.ack_by}</span>
              ) : (
                <Button
                  size="sm"
                  variant="secondary"
                  loading={ack.isPending && ack.variables === i.id}
                  onClick={() => ack.mutate(i.id)}
                >
                  Acknowledge
                </Button>
              ),
          },
        ]),
  ];

  const ruleCols: Column<AlertRule>[] = [
    {
      id: "name",
      header: "Rule",
      sortValue: (r) => r.name,
      cell: (r) => (
        <>
          <p className="font-semibold text-ink">{r.name}</p>
          <p className="text-caption text-ink-muted">{r.description}</p>
        </>
      ),
    },
    {
      id: "metric",
      header: "Metric",
      className: "hidden md:table-cell",
      sortValue: (r) => r.metric,
      cell: (r) => <span className="readout">{r.metric}</span>,
    },
    {
      id: "cond",
      header: "Condition",
      sortValue: (r) => r.threshold,
      cell: (r) => (
        <span className="readout">
          {r.comparator} {r.threshold}
          {r.window_s ? ` over ${r.window_s}s` : ""}
        </span>
      ),
    },
    {
      id: "sev",
      header: "Severity",
      sortValue: (r) => r.severity,
      cell: (r) => (
        <StatusBadge health={severityHealth(String(r.severity))} label={String(r.severity)} />
      ),
    },
    {
      id: "channels",
      header: "Channels",
      className: "hidden lg:table-cell",
      sortValue: (r) => r.channels.join(", "),
      cell: (r) => r.channels.join(", ") || "—",
    },
    {
      id: "enabled",
      header: "State",
      sortValue: (r) => (r.enabled ? 1 : 0),
      cell: (r) => (
        <StatusBadge health={r.enabled ? "ok" : "idle"} label={r.enabled ? "Enabled" : "Off"} />
      ),
    },
  ];

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-3">
        <Stat label="Firing" value={summary.data?.firing ?? "—"} />
        <Stat label="Resolved (24 h)" value={summary.data?.resolved_24h ?? "—"} />
        <Stat label="Enabled rules" value={summary.data?.rules_enabled ?? "—"} />
      </dl>

      <Panel>
        <PanelHeader
          title="Active incidents"
          description="Acknowledging records who saw the incident. It does not resolve it."
          actions={
            <>
              <Field label="Severity" className="w-40">
                {(p) => (
                  <Select {...p} value={severity} onChange={(e) => setSeverity(e.target.value)}>
                    <option value="all">All</option>
                    <option value="critical">Critical</option>
                    <option value="warning">Warning</option>
                    <option value="info">Info</option>
                  </Select>
                )}
              </Field>
              <Button
                variant="secondary"
                size="icon"
                aria-label="Refresh alerts"
                onClick={() => {
                  void firing.refetch();
                  void resolved.refetch();
                  void summary.refetch();
                }}
              >
                <RefreshCw className="size-4" aria-hidden />
              </Button>
            </>
          }
        />
        <DataTable<Incident>
          caption="Active incidents"
          rows={active}
          columns={incidentCols(false)}
          rowKey={(i) => String(i.id)}
          loading={firing.isLoading}
          searchText={(i) =>
            `${i.rule_name} ${i.summary ?? ""} ${i.metric} ${i.target ?? ""} ${i.severity}`
          }
          searchLabel="Filter active incidents…"
          empty={
            <EmptyState title="Nothing is firing">
              Alerts appear here when a rule's threshold is crossed.
            </EmptyState>
          }
        />
      </Panel>

      <Panel>
        <PanelHeader
          title="Recently resolved"
          description="The 100 most recent resolved incidents."
        />
        <DataTable<Incident>
          caption="Recently resolved incidents"
          rows={resolvedRows}
          columns={incidentCols(true)}
          rowKey={(i) => String(i.id)}
          loading={resolved.isLoading}
          searchText={(i) =>
            `${i.rule_name} ${i.summary ?? ""} ${i.metric} ${i.target ?? ""} ${i.severity}`
          }
          searchLabel="Filter resolved incidents…"
          toolbar={
            <Select
              aria-label="Resolved severity"
              className="w-36"
              value={resolvedSeverity}
              onChange={(e) => setResolvedSeverity(e.target.value)}
            >
              <option value="all">All severities</option>
              <option value="critical">Critical</option>
              <option value="warning">Warning</option>
              <option value="info">Info</option>
            </Select>
          }
          empty={
            <EmptyState title="No resolved incidents">
              Resolved incidents are kept here for review.
            </EmptyState>
          }
        />
      </Panel>

      <Panel>
        <PanelHeader
          title="Rules"
          description="Thresholds that raise incidents. Custom rules can be edited and deleted; built-in rules can be turned on or off."
          actions={
            <Button size="sm" onClick={() => setEditing("new")}>
              <Plus className="size-4" aria-hidden /> New rule
            </Button>
          }
        />
        <div className="border-b border-hairline p-4">
          <RuleTools />
        </div>
        <DataTable<AlertRule>
          caption="Alert rules"
          rows={filteredRules}
          columns={[
            ...ruleCols,
            {
              id: "actions",
              header: <span className="sr-only">Actions</span>,
              align: "right",
              cell: (r) => (
                <RowActions
                  actions={[
                    {
                      icon: PlugZap,
                      label: `Test ${r.name}`,
                      loading: ruleActions.test.isPending && ruleActions.test.variables === r.id,
                      onClick: () => ruleActions.test.mutate(r.id),
                    },
                    {
                      icon: Power,
                      label: r.enabled ? `Turn off ${r.name}` : `Turn on ${r.name}`,
                      tone: "accent",
                      onClick: () => ruleActions.toggle.mutate({ id: r.id, enabled: !r.enabled }),
                    },
                    {
                      icon: Pencil,
                      label: `Edit ${r.name}`,
                      onClick: () => setEditing(r),
                    },
                    {
                      icon: Trash2,
                      label: `Delete ${r.name}`,
                      tone: "danger",
                      hidden: !r.custom,
                      onClick: () => void ruleActions.removeWithConfirm(r),
                    },
                  ]}
                />
              ),
            },
          ]}
          rowKey={(r) => r.id}
          loading={rules.isLoading}
          searchText={(r) => `${r.name} ${r.description} ${r.metric} ${r.channels.join(" ")}`}
          searchLabel="Filter rules…"
          toolbar={
            <>
              <Select
                aria-label="Rule severity"
                className="w-36"
                value={ruleSeverity}
                onChange={(e) => setRuleSeverity(e.target.value)}
              >
                <option value="all">All severities</option>
                <option value="critical">Critical</option>
                <option value="warning">Warning</option>
                <option value="info">Info</option>
              </Select>
              <Select
                aria-label="Rule state"
                className="w-32"
                value={ruleState}
                onChange={(e) => setRuleState(e.target.value as "all" | "enabled" | "disabled")}
              >
                <option value="all">All states</option>
                <option value="enabled">Enabled</option>
                <option value="disabled">Disabled</option>
              </Select>
            </>
          }
          empty={
            <EmptyState title="No rules yet">Create a rule, or import a rules file.</EmptyState>
          }
        />
      </Panel>

      {com0.data && <Com0Panel cfg={com0.data} isAdmin />}
      {com0.data?.configured && <InboxPanel />}
      {editing && (
        <RuleDialog
          target={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </div>
  );
}

/** Verdicts from port_access_service._severity, labelled as in the legacy page. */
const PORT_SEVERITY: Record<string, { health: "ok" | "warn" | "down" | "idle"; label: string }> = {
  clean: { health: "ok", label: "all hits explained" },
  unexplained_hits: { health: "down", label: "unexplained hits on model ports" },
  unattributed_gpu_load: { health: "warn", label: "unattributed GPU load" },
  no_allowlist: { health: "warn", label: "agents without a trusted-IP allowlist" },
  no_agent_data: { health: "warn", label: "no agent reporting port data" },
  empty: { health: "idle", label: "no GPU hosts" },
  disabled: { health: "idle", label: "report disabled" },
};

const PEER_VERDICT: Record<string, { health: "ok" | "warn" | "down" | "idle"; label: string }> = {
  gateway: { health: "ok", label: "gateway" },
  trusted_proxy: { health: "ok", label: "trusted proxy" },
  trusted_by_agent: { health: "ok", label: "trusted by agent" },
  local: { health: "idle", label: "local" },
  unexplained: { health: "down", label: "unexplained" },
};

function peerVerdictBadge(peer: PortPeer): {
  health: "ok" | "warn" | "down" | "idle" | "unknown";
  label: string;
} {
  const mapped = peer.verdict ? PEER_VERDICT[peer.verdict] : undefined;
  if (mapped) {
    return mapped;
  }
  if (peer.verdict) {
    return {
      health: peer.explained === false ? "down" : peer.explained ? "ok" : "unknown",
      label: peer.verdict.replaceAll("_", " "),
    };
  }
  if (peer.explained === false) return { health: "down", label: "unexplained" };
  if (peer.gateway_routed) return { health: "ok", label: "gateway" };
  if (peer.trusted) return { health: "ok", label: "trusted" };
  return { health: "unknown", label: "observed" };
}

function peerSocketCount(peer: PortPeer): number | null {
  if (typeof peer.sockets === "number") return peer.sockets;
  if (typeof peer.count === "number") return peer.count;
  if (typeof peer.hits === "number") return peer.hits;
  return null;
}

function PeerBadgeList({ title, peers }: { title: string; peers: PortPeer[] }) {
  if (peers.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5 pl-4 text-caption">
      <span className="font-medium text-ink-muted">{title}:</span>
      {peers.map((peer) => {
        const count = peerSocketCount(peer);
        const verdict = peerVerdictBadge(peer);
        const key = `${peer.ip}-${peer.state ?? ""}-${peer.verdict ?? ""}-${count ?? ""}`;
        return (
          <span
            key={key}
            className="inline-flex flex-wrap items-center gap-1.5 rounded-control border border-hairline bg-inset/40 px-2 py-0.5"
          >
            <span className="readout text-ink">{peer.ip}</span>
            {count != null && (
              <span className="readout text-ink-muted">
                {count} {count === 1 ? "sock" : "socks"}
              </span>
            )}
            <StatusBadge health={verdict.health} label={verdict.label} />
          </span>
        );
      })}
    </div>
  );
}

function UnattributedGpuLoadPanel({ items }: { items: UnattributedGpuLoad[] }) {
  return (
    <Panel className="border-warn/50">
      <PanelHeader
        title={
          <span className="inline-flex items-center gap-2 text-warn">
            <AlertTriangle className="size-4 shrink-0" aria-hidden />
            Unattributed GPU load
          </span>
        }
        description="Active GPU utilization or power draw was detected without matching gateway traffic in the current window."
      />
      <div className="divide-y divide-hairline">
        {items.map((item) => {
          const models = item.models?.length ? item.models : item.model ? [item.model] : [];
          const key = `${item.host}-${item.server ?? ""}-${models.join(",")}-${(item.gpu_indices ?? []).join(",")}-${(item.pids ?? []).join(",")}`;
          return (
            <div key={key} className="space-y-2 px-4 py-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-ink">{item.host}</span>
                {item.server && <span className="readout text-ink-muted">{item.server}</span>}
                {models.length > 0 && (
                  <span className="readout text-caption text-ink-muted">{models.join(", ")}</span>
                )}
                {item.gpu_indices && item.gpu_indices.length > 0 && (
                  <StatusBadge
                    health="warn"
                    label={item.gpu_indices.map((i) => `GPU${i}`).join(", ")}
                  />
                )}
                {item.util_pct != null && (
                  <span className="readout text-caption font-semibold text-warn">
                    {Math.round(item.util_pct)}% util
                  </span>
                )}
                {item.power_w != null && (
                  <span className="readout text-caption text-ink-muted">
                    {Math.round(item.power_w)} W
                  </span>
                )}
              </div>
              <p className="text-caption text-ink-muted">
                PIDs: {item.pids && item.pids.length > 0 ? item.pids.join(", ") : "—"}
                {" · "}Gateway in-flight: {item.gateway_inflight ?? "—"}
                {" · "}Gateway tok/s:{" "}
                {item.gateway_tok_s != null ? item.gateway_tok_s.toFixed(1) : "—"}
                {item.reason ? ` · ${item.reason}` : ""}
              </p>
              {item.active_peers && item.active_peers.length > 0 && (
                <PeerBadgeList title="Active (ESTABLISHED)" peers={item.active_peers} />
              )}
            </div>
          );
        })}
      </div>
    </Panel>
  );
}

function traceVerdictBadge(trace: PortAccessTrace): {
  health: "ok" | "warn" | "down" | "idle" | "unknown";
  label: string;
} {
  if (trace.verdict === "unattributed_gpu_load") {
    return { health: "warn", label: "unattributed GPU" };
  }
  const mapped = PEER_VERDICT[trace.verdict];
  if (mapped) return mapped;
  return {
    health: trace.explained ? "idle" : "down",
    label: trace.verdict.replaceAll("_", " "),
  };
}

function DirectPortTracesPanel({ traces }: { traces: PortAccessTrace[] }) {
  const [onlyUnexplained, setOnlyUnexplained] = useState(false);
  const [search, setSearch] = useState("");

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return traces.filter((t) => {
      if (onlyUnexplained && t.explained) return false;
      if (!q) return true;
      const hay = [
        t.host,
        t.port != null ? String(t.port) : "",
        t.server ?? "",
        t.peer_ip ?? "",
        t.verdict,
        t.detail ?? "",
        ...(t.models ?? []),
        ...(t.worker_pids ?? []).map(String),
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [traces, onlyUnexplained, search]);

  const cols: Column<PortAccessTrace>[] = [
    {
      id: "time",
      header: "Time",
      sortValue: (t) => parseUtc(t.timestamp)?.getTime() ?? 0,
      cell: (t) => (
        <div className="whitespace-nowrap">
          <div className="readout text-sm text-ink">{fmtAge(t.timestamp)}</div>
          <div className="text-caption text-ink-muted">{when(t.timestamp)}</div>
        </div>
      ),
    },
    {
      id: "target",
      header: "Host : Port",
      sortValue: (t) => `${t.host}:${t.port ?? 0}`,
      cell: (t) => (
        <div className="min-w-36 space-y-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-semibold text-ink">{t.host || "—"}</span>
            {t.port != null && <span className="readout text-ink-muted">:{t.port}</span>}
            {t.server && <span className="readout text-caption text-ink-muted">({t.server})</span>}
          </div>
          {t.models && t.models.length > 0 && (
            <div className="readout text-caption text-ink-muted">{t.models.join(", ")}</div>
          )}
        </div>
      ),
    },
    {
      id: "caller",
      header: "Direct caller / PIDs",
      sortValue: (t) => t.peer_ip ?? (t.worker_pids ?? []).join(","),
      cell: (t) => (
        <div className="space-y-0.5 text-caption">
          <div className="readout text-sm text-ink">
            {t.peer_ip ??
              (t.worker_pids && t.worker_pids.length > 0
                ? `PIDs ${t.worker_pids.join(", ")}`
                : "direct host traffic")}
          </div>
          <div className="text-ink-muted">
            {t.access_mode ?? "direct"}
            {t.egress_ip ? ` · gw egress ${t.egress_ip}` : ""}
          </div>
        </div>
      ),
    },
    {
      id: "verdict",
      header: "Verdict",
      sortValue: (t) => t.verdict,
      cell: (t) => {
        const badge = traceVerdictBadge(t);
        return (
          <div className="space-y-1">
            <StatusBadge health={badge.health} label={badge.label} />
            {t.reasons && t.reasons.length > 0 && (
              <div className="text-caption text-ink-muted">{t.reasons.join(", ")}</div>
            )}
          </div>
        );
      },
    },
    {
      id: "activity",
      header: "Activity",
      sortValue: (t) => (t.hits_delta ?? 0) + (t.active_connections ?? 0) + (t.util_pct ?? 0),
      cell: (t) => (
        <div className="readout space-y-0.5 text-caption text-ink-muted">
          {(t.hits_delta ?? 0) > 0 || (t.total_hits ?? 0) > 0 ? (
            <div className="text-ink">
              {(t.hits_delta ?? 0) > 0 ? `+${t.hits_delta} hits · ` : ""}
              {t.total_hits ?? 0} total
            </div>
          ) : null}
          {(t.active_connections ?? 0) > 0 || (t.recent_time_wait ?? 0) > 0 ? (
            <div>
              {t.active_connections ?? 0} ESTABLISHED · {t.recent_time_wait ?? 0} TIME_WAIT
            </div>
          ) : null}
          {t.util_pct != null && (
            <div className="text-warn">
              {Math.round(t.util_pct)}% GPU util
              {t.gpu_indices && t.gpu_indices.length > 0
                ? ` (GPU${t.gpu_indices.join(", GPU")})`
                : ""}
            </div>
          )}
        </div>
      ),
    },
    {
      id: "detail",
      header: "Trace details",
      cell: (t) => (
        <div className="max-w-sm space-y-0.5 text-caption text-ink-muted">
          <p className="text-ink">{t.detail ?? "—"}</p>
          {t.worker_pids && t.worker_pids.length > 0 && t.peer_ip && (
            <p className="readout">PIDs: {t.worker_pids.join(", ")}</p>
          )}
        </div>
      ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Recorded direct port access traces"
        description="Trace events recorded when connections hit host model ports outside the gateway or GPUs run without matching gateway traffic."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Input
              aria-label="Filter direct access traces"
              placeholder="Filter host, IP, model, PID…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="h-8 w-52 text-xs"
            />
            <Button
              type="button"
              size="sm"
              variant={onlyUnexplained ? "primary" : "secondary"}
              onClick={() => setOnlyUnexplained((v) => !v)}
            >
              {onlyUnexplained ? "Unexplained only" : "All direct traces"}
            </Button>
          </div>
        }
      />
      <DataTable
        caption="Recorded direct port access traces"
        rows={filtered}
        columns={cols}
        rowKey={(t) => t.trace_id}
        empty={
          <EmptyState title="No direct port access traces recorded yet">
            When a caller hits a host model port directly without going through this gateway, trace
            details (timestamp, host, port, peer IP, socket state, models and worker PIDs) appear
            here.
          </EmptyState>
        }
      />
    </Panel>
  );
}

export function PortAccessTab() {
  const q = useQuery(portAccessQuery);
  const qc = useQueryClient();
  const report: PortReport | undefined = q.data;
  const traces = report?.traces ?? [];
  const refresh = async () => {
    qc.setQueryData(
      portAccessQuery.queryKey,
      await api<PortReport>("/admin/observability/port-access?refresh=true"),
    );
  };
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="max-w-3xl text-sm text-ink-muted">
          {report?.explanation ?? "Checking the ports the GPU agents watch."}
        </p>
        <div className="flex items-center gap-2">
          {report && (
            <StatusBadge
              health={PORT_SEVERITY[report.severity]?.health ?? "unknown"}
              label={PORT_SEVERITY[report.severity]?.label ?? report.severity}
            />
          )}
          <Button
            variant="secondary"
            size="md"
            onClick={() => void refresh()}
            loading={q.isFetching}
          >
            <RefreshCw className="size-4" aria-hidden /> Refresh
          </Button>
        </div>
      </div>
      {report && (
        <dl className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-5">
          <Stat
            label="Ports watched"
            value={`${report.totals.ports_watched} (${report.totals.ports_listening} listening)`}
          />
          <Stat label="Hits" value={report.totals.hits} />
          <Stat label="Unexplained hits" value={report.totals.hits_unexplained} />
          <Stat label="Gateway-routed" value={report.totals.routed_requests} />
          <Stat label="Recorded traces" value={report.totals.direct_traces ?? traces.length} />
        </dl>
      )}
      {report?.diagnostics && <DirectTraceDiagnosticsPanel diag={report.diagnostics} />}
      {report && (report.unattributed_gpu_load?.length ?? 0) > 0 && (
        <UnattributedGpuLoadPanel items={report.unattributed_gpu_load ?? []} />
      )}
      {report && <DirectPortTracesPanel traces={traces} />}
      {report && (report.deployed_servers?.length ?? 0) > 0 && (
        <DeployedServersPortPanel servers={report.deployed_servers ?? []} />
      )}
      {report && report.hosts.length === 0 && (report.deployed_servers?.length ?? 0) === 0 && (
        <EmptyState title="No GPU hosts report port data">
          Run the GPU agent with --watch-ports on each model host to see direct connections.
        </EmptyState>
      )}
      {report && report.hosts.length === 0 && (report.deployed_servers?.length ?? 0) > 0 && (
        <p className="text-caption text-ink-muted">
          No GPU agent is running with --watch-ports for Layer-4 connection counts; showing deployed
          ports from added model servers and Docker/Kubernetes cross-checks above.
        </p>
      )}
      {report?.hosts.map((h) => (
        <PortHostCard key={h.host} host={h} />
      ))}
      <ExplainKey />
    </div>
  );
}

function DirectTraceDiagnosticsPanel({ diag }: { diag: NonNullable<PortReport["diagnostics"]> }) {
  const items: Array<[string, string | number]> = [
    ["Hosts reporting", `${diag.hosts_reporting} / ${diag.hosts_total}`],
    ["Ports listening", `${diag.ports_listening} / ${diag.ports_watched}`],
    ["Socket peers", diag.active_socket_peers],
    ["Routed (gateway)", diag.routed_connections],
    ["Direct candidates", diag.direct_candidates],
    ["Excluded self/egress", diag.excluded_self_egress],
    ["Excluded trusted", diag.excluded_trusted],
    ["Excluded GPU noise", diag.excluded_gpu_noise],
    ["Cooldown suppressed", diag.cooldown_suppressed],
    ["Unexplained", diag.unexplained_connections],
    ["Redis replication", diag.redis_replication],
    [
      "Last snapshot",
      diag.last_snapshot_at ? (parseUtc(diag.last_snapshot_at)?.toLocaleTimeString() ?? "—") : "—",
    ],
  ];
  return (
    <Panel>
      <PanelHeader
        title="Direct trace diagnostics"
        description="Shows why socket observations were recorded, deduplicated, or excluded."
      />
      <dl className="grid grid-cols-2 gap-3 p-4 sm:grid-cols-3 lg:grid-cols-6">
        {items.map(([label, value]) => (
          <div key={label} className="rounded-control border border-hairline bg-inset/40 px-3 py-2">
            <dt className="text-micro font-medium text-ink-faint">{label}</dt>
            <dd className="readout mt-0.5 text-sm font-semibold text-ink">{value}</dd>
          </div>
        ))}
      </dl>
    </Panel>
  );
}

/** Map a raw API key to its token hash, as the port-access panel does. Only the hash is returned. */
function ExplainKey() {
  const [key, setKey] = useState("");
  const [hash, setHash] = useState<string>();
  const explain = useApiMutation(
    (k: string) =>
      api<{ key_hash: string | null }>("/admin/observability/port-access/explain", {
        method: "POST",
        body: { key: k },
      }),
    { onSuccess: (r) => setHash(r.key_hash ?? "No token matches this key") },
  );
  return (
    <Panel>
      <PanelHeader
        title="Explain an API key"
        description="Paste a key seen on a port to find which token it belongs to. The key is not stored."
      />
      <form
        className="flex flex-wrap items-end gap-3 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          if (key.trim()) explain.mutate(key.trim());
        }}
      >
        <Field label="API key" className="min-w-64 flex-1">
          {(p) => (
            <Input
              {...p}
              type="password"
              autoComplete="off"
              value={key}
              onChange={(e) => setKey(e.target.value)}
            />
          )}
        </Field>
        <Button type="submit" variant="secondary" loading={explain.isPending}>
          Explain
        </Button>
        {hash && (
          <p role="status" className="readout text-sm">
            {hash}
          </p>
        )}
      </form>
    </Panel>
  );
}

function DeployedServersPortPanel({
  servers,
}: {
  servers: NonNullable<PortReport["deployed_servers"]>;
}) {
  return (
    <Panel>
      <PanelHeader
        title="Deployed model servers · Nginx & direct port map"
        description="Ports extracted from added model servers, classified as Nginx/reverse proxy vs direct access and cross-checked with Docker & Kubernetes deployments."
      />
      <div className="divide-y divide-hairline">
        {servers.map((s) => (
          <div
            key={`${s.server}-${s.url}`}
            className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 text-sm"
          >
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-semibold text-ink">{s.server}</span>
                <span className="readout text-caption text-ink-muted">
                  {s.host}
                  {s.port != null ? `:${s.port}` : ""}
                </span>
                <StatusBadge
                  health={s.access_mode === "nginx_proxy" ? "ok" : "warn"}
                  label={s.access_label}
                />
                <StatusBadge
                  health={
                    s.cross_check_status === "matched"
                      ? "ok"
                      : s.cross_check_status === "proxy_fronted"
                        ? "idle"
                        : "warn"
                  }
                  label={
                    s.cross_check_status === "matched"
                      ? "Docker/K8s matched"
                      : s.cross_check_status === "proxy_fronted"
                        ? "Proxy-fronted"
                        : "Unverified host port"
                  }
                />
              </div>
              <p className="text-caption text-ink-muted">
                Models: {s.models.length > 0 ? s.models.join(", ") : "none reported"}
                {s.docker_match &&
                  ` · Docker: ${s.docker_match.container} (${s.docker_match.host}${
                    s.docker_match.ports.length > 0 ? ` :${s.docker_match.ports.join(", :")}` : ""
                  })`}
                {s.k8s_match &&
                  ` · K8s: ${[
                    s.k8s_match.cluster,
                    s.k8s_match.namespace,
                    s.k8s_match.service || s.k8s_match.pod,
                  ]
                    .filter(Boolean)
                    .join("/")}`}
                {s.port_watched &&
                  ` · Agent watch: ${s.port_listening ? "listening" : "closed"} (${s.port_hits} hits)`}
              </p>
              {!s.port_watched && s.port_watch_hint && (
                <p className="text-caption text-warn">{s.port_watch_hint}</p>
              )}
            </div>
          </div>
        ))}
      </div>
    </Panel>
  );
}

function PortHostCard({ host: h }: { host: PortHost }) {
  return (
    <Panel>
      <PanelHeader
        title={h.host}
        description={`${h.url ?? "no URL"} · egress ${h.egress_ip ?? "—"} · trusted ${h.trusted_ips?.join(", ") || "none configured"}${h.observed_at ? ` · observed ${fmtAge(h.observed_at)}` : ""}`}
        actions={
          <span
            className={
              h.hits_unexplained > 0
                ? "text-caption font-semibold text-down"
                : "text-caption text-ink-muted"
            }
          >
            {h.hits} hits · {h.hits_unexplained} unexplained · {h.gateway_hits} routed
          </span>
        }
      />
      <div className="space-y-3 p-4">
        {!h.reporting && (
          <p className="text-caption text-warn">
            {h.error ?? "The agent did not report port data."}
          </p>
        )}
        {h.reporting && h.error && <p className="text-caption text-warn">{h.error}</p>}
        {h.note && <p className="text-caption text-ink-muted">{h.note}</p>}
        {(h.ports ?? []).map((p) => {
          const activePeers = p.active_peers ?? [];
          const timeWaitPeers = p.time_wait_peers ?? [];
          const hasActive = (p.active_connections ?? 0) > 0 || activePeers.length > 0;
          const hasTimeWait = (p.recent_time_wait ?? 0) > 0 || timeWaitPeers.length > 0;
          return (
            <div key={p.port} className="space-y-1.5">
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <span className="readout font-semibold">:{p.port}</span>
                <StatusBadge
                  health={p.listening ? "ok" : "warn"}
                  label={p.listening ? "listening" : "not listening"}
                />
                <StatusBadge
                  health={p.gateway_routed ? "ok" : "idle"}
                  label={p.gateway_routed ? "gateway routed here" : "no gateway traffic in window"}
                />
                {hasActive && (
                  <StatusBadge
                    health="ok"
                    label={`${p.active_connections ?? activePeers.length} ESTABLISHED`}
                  />
                )}
                {hasTimeWait && (
                  <StatusBadge
                    health="idle"
                    label={`${p.recent_time_wait ?? timeWaitPeers.length} TIME_WAIT`}
                  />
                )}
                <span className="text-caption text-ink-muted">
                  {[p.kind, (p.engines ?? []).join("/"), (p.models ?? []).join("/")]
                    .filter(Boolean)
                    .join(" · ") || "—"}
                </span>
              </div>
              <PeerBadgeList title="Active (ESTABLISHED)" peers={activePeers} />
              <PeerBadgeList title="Short-lived (TIME_WAIT)" peers={timeWaitPeers} />
            </div>
          );
        })}
      </div>
    </Panel>
  );
}
