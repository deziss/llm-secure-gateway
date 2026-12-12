import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Pencil, PlugZap, Plus, Power, RefreshCw, Trash2 } from "lucide-react";
import { useCallback, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { StatusBadge } from "@/components/ui/status";
import { Tabs } from "@/components/ui/tabs";
import { RuleDialog, RuleTools, useRuleActions } from "@/features/observability/alerts-admin";
import {
  alertRulesQuery,
  alertSummaryQuery,
  com0Query,
  inboxQuery,
  incidentsQuery,
} from "@/features/observability/api";
import { Com0Panel, InboxPanel } from "@/features/observability/com0-admin";
import { LockedPanel } from "@/features/observability/locked";
import { severityHealth, sortIncidents } from "@/features/observability/logic";
import type { AlertRule, Incident } from "@/features/observability/types";
import { hasCap, useUIContext } from "@/features/session/api";
import { api } from "@/lib/api";
import { parseUtc } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";

const route = getRouteApi("/_admin/observe/alerts");

const ALERTS_TABS = [
  { value: "incidents", label: "Incidents" },
  { value: "rules", label: "Rules" },
  { value: "inbox", label: "Com0 Inbox" },
] as const;

export type AlertsTabValue = (typeof ALERTS_TABS)[number]["value"];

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

export function AlertsPage() {
  const ctx = useUIContext();
  const enabled = hasCap(ctx, "alert_center");
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();

  const summary = useQuery({ ...alertSummaryQuery, enabled });
  const com0 = useQuery({ ...com0Query, enabled });
  const inbox = useQuery({ ...inboxQuery, enabled: enabled && Boolean(com0.data?.configured) });

  const setTab = useCallback(
    (next: AlertsTabValue) =>
      void navigate({ search: (s) => ({ ...s, tab: next }), replace: true }),
    [navigate],
  );

  if (!enabled) {
    return (
      <Page>
        <PageHeader
          title="Alerts"
          description="Threshold rules, active incidents and Com0 inbox."
        />
        <LockedPanel tier={ctx.tier} title="Alert Center">
          Alert rules, incidents and notification delivery are part of the Pro plan.
        </LockedPanel>
      </Page>
    );
  }

  return (
    <Page>
      <PageHeader
        title="Alerts"
        description="Incidents, threshold rules and Com0 notification delivery."
      />

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 md:grid-cols-4">
        <Stat label="Firing" value={summary.data?.firing ?? "—"} />
        <Stat label="Resolved (24 h)" value={summary.data?.resolved_24h ?? "—"} />
        <Stat label="Enabled rules" value={summary.data?.rules_enabled ?? "—"} />
        <Stat
          label="Unread inbox"
          value={com0.data?.configured ? (inbox.data?.counts?.unread ?? 0) : "—"}
        />
      </dl>

      <Tabs value={tab} onValueChange={setTab} tabs={ALERTS_TABS} label="Alert Center sections" />

      <div role="tabpanel" aria-label={ALERTS_TABS.find((t) => t.value === tab)?.label}>
        {tab === "incidents" && <IncidentsPanel />}
        {tab === "rules" && <RulesPanel />}
        {tab === "inbox" && (
          <div className="space-y-4">
            {com0.data && <Com0Panel cfg={com0.data} isAdmin />}
            {com0.data?.configured ? (
              <InboxPanel />
            ) : (
              <EmptyState title="Com0 is not configured">
                Save your Com0 API key and project settings above to view delivered notifications.
              </EmptyState>
            )}
          </div>
        )}
      </div>
    </Page>
  );
}

function IncidentsPanel() {
  const summary = useQuery(alertSummaryQuery);
  const firing = useQuery(incidentsQuery("firing"));
  const resolved = useQuery(incidentsQuery("resolved"));
  const [severity, setSeverity] = useState("all");
  const [resolvedSeverity, setResolvedSeverity] = useState("all");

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

  return (
    <div className="space-y-4">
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
    </div>
  );
}

function RulesPanel() {
  const rules = useQuery(alertRulesQuery);
  const ruleActions = useRuleActions();
  const [editing, setEditing] = useState<AlertRule | "new" | null>(null);
  const [ruleSeverity, setRuleSeverity] = useState("all");
  const [ruleState, setRuleState] = useState<"all" | "enabled" | "disabled">("all");

  const filteredRules = useMemo(
    () =>
      rules.data?.filter(
        (r) =>
          (ruleSeverity === "all" || r.severity === ruleSeverity) &&
          (ruleState === "all" || (ruleState === "enabled" ? r.enabled : !r.enabled)),
      ),
    [rules.data, ruleSeverity, ruleState],
  );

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
  ];

  return (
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
        columns={ruleCols}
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
        empty={<EmptyState title="No rules yet">Create a rule, or import a rules file.</EmptyState>}
      />
      {editing && (
        <RuleDialog
          target={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </Panel>
  );
}
