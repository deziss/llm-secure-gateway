import { useQuery } from "@tanstack/react-query";
import {
  CheckCircle2,
  Clock,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  ShieldOff,
  TriangleAlert,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { ApiError } from "@/lib/errors";
import { fmtAge, fmtNumber, parseUtc } from "@/lib/format";
import {
  type SecOpsIncident,
  type SecOpsIncidentStatus,
  type SecOpsTimelineEvent,
  secopsIncidentDetailQuery,
  secopsIncidentsQuery,
  secopsSummaryQuery,
  useUpdateIncidentStatus,
} from "./api";
import { decisionHealth, decisionLabel } from "./audit-logic";

const timeShort = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });
const timeFull = new Intl.DateTimeFormat(undefined, { dateStyle: "full", timeStyle: "long" });

const CATEGORY_OPTIONS = [
  { value: "", label: "All categories" },
  { value: "OWASP-LLM01", label: "OWASP-LLM01 · Prompt injection" },
  { value: "OWASP-LLM06", label: "OWASP-LLM06 · Sensitive info" },
  { value: "OWASP-LLM08", label: "OWASP-LLM08 · Agency & MCP" },
  { value: "GOV-POLICY", label: "GOV-POLICY · Governance" },
  { value: "INFRA-ACCESS", label: "INFRA-ACCESS · Infra & auth" },
] as const;

const STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "open", label: "Open" },
  { value: "acknowledged", label: "Acknowledged" },
  { value: "resolved", label: "Resolved" },
  { value: "false_positive", label: "False positive" },
] as const;

const SEVERITY_OPTIONS = [
  { value: "", label: "All severities" },
  { value: "critical", label: "Critical" },
  { value: "high", label: "High" },
  { value: "medium", label: "Medium" },
  { value: "low", label: "Low" },
] as const;

function severityHealth(sev: string): Health {
  if (sev === "critical" || sev === "high") return "down";
  if (sev === "medium") return "warn";
  if (sev === "low") return "idle";
  return "unknown";
}

function statusHealth(status: SecOpsIncidentStatus): Health {
  switch (status) {
    case "open":
      return "down";
    case "acknowledged":
      return "warn";
    case "resolved":
      return "ok";
    case "false_positive":
      return "idle";
  }
}

function statusLabel(status: SecOpsIncidentStatus): string {
  return status === "false_positive" ? "False positive" : status;
}

export function SecOpsPanel() {
  const [windowHours, setWindowHours] = useState<number>(24);
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [severityFilter, setSeverityFilter] = useState<string>("");
  const [categoryFilter, setCategoryFilter] = useState<string>("");
  const [ownerFilter, setOwnerFilter] = useState<string>("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [note, setNote] = useState("");

  const summary = useQuery(secopsSummaryQuery(windowHours));
  const list = useQuery(
    secopsIncidentsQuery({
      status: statusFilter || undefined,
      severity: severityFilter || undefined,
      category: categoryFilter || undefined,
      owner_id: ownerFilter.trim() || undefined,
      limit: 100,
      offset: 0,
    }),
  );

  const incidents = list.data?.incidents ?? [];

  useEffect(() => {
    if (incidents.length === 0) {
      if (selectedId !== null) setSelectedId(null);
      return;
    }
    if (!selectedId || !incidents.some((i) => i.incident_id === selectedId)) {
      setSelectedId(incidents[0]?.incident_id ?? null);
    }
  }, [incidents, selectedId]);

  const detail = useQuery({
    ...secopsIncidentDetailQuery(selectedId ?? ""),
    enabled: Boolean(selectedId),
  });

  const selectedIncident = useMemo(
    () => detail.data ?? incidents.find((i) => i.incident_id === selectedId) ?? null,
    [detail.data, incidents, selectedId],
  );

  const updateStatus = useUpdateIncidentStatus();

  const columns: Column<SecOpsIncident>[] = [
    {
      id: "severity",
      header: "Severity",
      sortValue: (i) => i.severity,
      cell: (i) => <StatusBadge health={severityHealth(i.severity)} label={i.severity} />,
    },
    {
      id: "title",
      header: "Incident",
      sortValue: (i) => i.title,
      cell: (i) => (
        <div className="min-w-0">
          <p
            className={
              i.incident_id === selectedId
                ? "font-semibold text-accent-fg truncate max-w-md"
                : "font-semibold text-ink truncate max-w-md"
            }
          >
            {i.title}
          </p>
          <div className="mt-1 flex flex-wrap items-center gap-1">
            {i.categories.map((cat) => (
              <Badge key={cat} tone="neutral">
                {cat}
              </Badge>
            ))}
            <span className="readout text-micro text-ink-faint">{i.incident_id}</span>
          </div>
        </div>
      ),
    },
    {
      id: "identity",
      header: "Identity / Tenant",
      sortValue: (i) => `${i.owner_id} ${i.identity}`,
      cell: (i) => (
        <div className="min-w-0">
          <p className="truncate text-sm text-ink">{i.identity}</p>
          <p className="readout truncate text-micro text-ink-faint">tenant: {i.owner_id}</p>
        </div>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (i) => i.status,
      cell: (i) => <StatusBadge health={statusHealth(i.status)} label={statusLabel(i.status)} />,
    },
    {
      id: "events",
      header: "Events",
      align: "right",
      sortValue: (i) => i.event_count,
      cell: (i) => <span className="readout">{fmtNumber(i.event_count)}</span>,
    },
    {
      id: "updated",
      header: "Updated",
      sortValue: (i) => i.updated_at,
      cell: (i) => {
        const d = parseUtc(i.updated_at);
        return (
          <time
            dateTime={d?.toISOString()}
            title={d ? timeFull.format(d) : undefined}
            className="readout whitespace-nowrap text-caption text-ink-muted"
          >
            {fmtAge(i.updated_at)}
          </time>
        );
      },
    },
  ];

  const criticalHighCount =
    (summary.data?.by_severity?.critical ?? 0) + (summary.data?.by_severity?.high ?? 0);

  const handleTransition = (status: SecOpsIncidentStatus) => {
    if (!selectedIncident) return;
    updateStatus.mutate(
      { incidentId: selectedIncident.incident_id, status, note },
      { onSuccess: () => setNote("") },
    );
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <label htmlFor="secops-window" className="text-caption font-medium text-ink-muted">
            Window
          </label>
          <Select
            id="secops-window"
            aria-label="SecOps summary window"
            value={String(windowHours)}
            onChange={(e) => setWindowHours(Number(e.target.value) || 24)}
            className="w-36"
          >
            <option value="24">Last 24 hours</option>
            <option value="168">Last 7 days</option>
            <option value="720">Last 30 days</option>
          </Select>
        </div>
        <Button
          size="sm"
          onClick={() => {
            void summary.refetch();
            void list.refetch();
            if (selectedId) void detail.refetch();
          }}
          loading={list.isFetching && !list.isPending}
        >
          <RefreshCw aria-hidden /> Refresh
        </Button>
      </div>

      {/* SecOps KPIs */}
      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-4">
        <Stat
          label="Open incidents"
          value={summary.data ? fmtNumber(summary.data.open_incidents) : "—"}
          sub={
            summary.data
              ? `${fmtNumber(summary.data.by_status?.acknowledged ?? 0)} acknowledged`
              : undefined
          }
        />
        <Stat
          label="Critical / High"
          value={summary.data ? fmtNumber(criticalHighCount) : "—"}
          sub={
            summary.data
              ? `${fmtNumber(summary.data.by_severity?.critical ?? 0)} critical · ${fmtNumber(summary.data.by_severity?.high ?? 0)} high`
              : undefined
          }
        />
        <Stat
          label="Correlation window"
          value={`${summary.data?.window_hours ?? windowHours}h`}
          sub={
            summary.data ? `${fmtNumber(summary.data.pending_staged)} staged event(s)` : undefined
          }
        />
        <Stat
          label="Incidents in window"
          value={summary.data ? fmtNumber(summary.data.total_incidents) : "—"}
          sub={
            summary.data
              ? `${fmtNumber(summary.data.notifications_sent)} alert(s) dispatched`
              : undefined
          }
        />
      </dl>

      {/* Filterable Incidents Table */}
      <Panel>
        <PanelHeader
          icon={<ShieldAlert aria-hidden />}
          title="Correlated security incidents"
          description="Multi-event timelines grouped per tenant, run, identity and source IP. Select a row to inspect its chronological timeline."
        />
        <form
          aria-label="Filter SecOps incidents"
          onSubmit={(e) => e.preventDefault()}
          className="grid gap-3 border-b border-hairline p-4 md:grid-cols-4 md:items-start"
        >
          <Field label="Status">
            {(p) => (
              <Select {...p} value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
                {STATUS_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Severity">
            {(p) => (
              <Select
                {...p}
                value={severityFilter}
                onChange={(e) => setSeverityFilter(e.target.value)}
              >
                {SEVERITY_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Category">
            {(p) => (
              <Select
                {...p}
                value={categoryFilter}
                onChange={(e) => setCategoryFilter(e.target.value)}
              >
                {CATEGORY_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Tenant / owner ID">
            {(p) => (
              <Input
                {...p}
                type="search"
                value={ownerFilter}
                onChange={(e) => setOwnerFilter(e.target.value)}
                placeholder="Filter by owner_id"
                maxLength={128}
              />
            )}
          </Field>
        </form>

        {list.error ? (
          <div role="alert" className="flex flex-wrap items-center gap-3 p-6 text-sm">
            <TriangleAlert className="size-4 text-down" aria-hidden />
            <span className="text-ink">
              Couldn't load SecOps incidents (
              {list.error instanceof ApiError ? list.error.message : "network error"}).
            </span>
            <Button size="sm" onClick={() => list.refetch()}>
              Try again
            </Button>
          </div>
        ) : list.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-8" />
            <Skeleton className="h-8" />
            <Skeleton className="h-8" />
          </div>
        ) : (
          <DataTable
            caption="SecOps security incidents"
            rows={incidents}
            rowKey={(i) => i.incident_id}
            columns={columns}
            onRowClick={(i) => setSelectedId(i.incident_id)}
            pageSize={15}
            empty={
              <EmptyState title="No security incidents match these filters.">
                Correlated prompt injections, guardrail blocks, secret detections, MCP tool denials
                and auth failures appear here automatically.
              </EmptyState>
            }
          />
        )}
      </Panel>

      {/* Interactive Chronological Incident Timeline Detail Panel */}
      {selectedIncident && (
        <IncidentTimelinePanel
          incident={selectedIncident}
          note={note}
          onNoteChange={setNote}
          onTransition={handleTransition}
          isMutating={updateStatus.isPending}
        />
      )}
    </div>
  );
}

function IncidentTimelinePanel({
  incident,
  note,
  onNoteChange,
  onTransition,
  isMutating,
}: {
  incident: SecOpsIncident;
  note: string;
  onNoteChange: (v: string) => void;
  onTransition: (status: SecOpsIncidentStatus) => void;
  isMutating: boolean;
}) {
  const chronological = useMemo(
    () => [...incident.timeline].sort((a, b) => a.ts - b.ts),
    [incident.timeline],
  );

  return (
    <Panel>
      <PanelHeader
        icon={<Clock aria-hidden />}
        title={
          <span className="flex flex-wrap items-center gap-2">
            <span>Incident timeline</span>
            <span className="readout text-caption font-normal text-ink-faint">
              {incident.incident_id}
            </span>
          </span>
        }
        description={incident.title}
        actions={
          <div className="flex items-center gap-2">
            <StatusBadge health={severityHealth(incident.severity)} label={incident.severity} />
            <StatusBadge
              health={statusHealth(incident.status)}
              label={statusLabel(incident.status)}
            />
          </div>
        }
      />

      <div className="space-y-4 p-4">
        {/* Incident Metadata Summary */}
        <div className="flex flex-wrap gap-x-6 gap-y-2 rounded-control border border-hairline bg-inset/40 px-3.5 py-2.5 text-caption">
          <div>
            <span className="text-ink-faint">Tenant: </span>
            <span className="readout font-medium text-ink">{incident.owner_id}</span>
          </div>
          <div>
            <span className="text-ink-faint">Identity: </span>
            <span className="readout font-medium text-ink">{incident.identity}</span>
          </div>
          {incident.run_id && (
            <div>
              <span className="text-ink-faint">Run ID: </span>
              <span className="readout font-medium text-ink">{incident.run_id}</span>
            </div>
          )}
          {incident.ip_address && (
            <div>
              <span className="text-ink-faint">IP: </span>
              <span className="readout font-medium text-ink">{incident.ip_address}</span>
            </div>
          )}
          <div>
            <span className="text-ink-faint">Correlation key: </span>
            <span className="readout text-ink-muted">{incident.correlation_key}</span>
          </div>
        </div>

        {/* Triage Actions (CSRF-safe PATCH via api helper) */}
        <div className="flex flex-col gap-2 rounded-control border border-hairline bg-inset/20 p-3 sm:flex-row sm:items-center sm:justify-between">
          <Input
            aria-label="Incident resolution note"
            value={note}
            onChange={(e) => onNoteChange(e.target.value)}
            maxLength={2000}
            placeholder="Optional analyst note (recorded in audit log)"
            className="sm:max-w-md"
          />
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="secondary"
              disabled={isMutating || incident.status === "acknowledged"}
              loading={isMutating}
              onClick={() => onTransition("acknowledged")}
            >
              <ShieldCheck aria-hidden /> Acknowledge
            </Button>
            <Button
              size="sm"
              variant="primary"
              disabled={isMutating || incident.status === "resolved"}
              loading={isMutating}
              onClick={() => onTransition("resolved")}
            >
              <CheckCircle2 aria-hidden /> Resolve
            </Button>
            <Button
              size="sm"
              variant="ghost"
              disabled={isMutating || incident.status === "false_positive"}
              loading={isMutating}
              onClick={() => onTransition("false_positive")}
            >
              <ShieldOff aria-hidden /> False Positive
            </Button>
          </div>
        </div>

        {/* Chronological Event Timeline */}
        <div className="space-y-2">
          <h3 className="sign text-ink-muted">Chronological events ({chronological.length})</h3>
          <ol className="relative ml-2 space-y-3 border-l border-hairline pl-5">
            {chronological.map((ev) => (
              <TimelineEventRow
                key={`${ev.timestamp}-${ev.ts}-${ev.event_type}-${ev.resource}`}
                event={ev}
              />
            ))}
          </ol>
        </div>

        {/* Lifecycle Notes */}
        {incident.notes.length > 0 && (
          <div className="space-y-2 border-t border-hairline pt-3">
            <h3 className="sign text-ink-muted">Analyst activity ({incident.notes.length})</h3>
            <ul className="space-y-1.5 text-caption">
              {incident.notes.map((n) => {
                const dt = parseUtc(n.timestamp);
                return (
                  <li
                    key={`${n.timestamp}-${n.actor}-${n.status}`}
                    className="flex flex-wrap items-center gap-2 rounded-control bg-inset/40 px-3 py-1.5"
                  >
                    <span className="readout text-ink-faint">
                      {dt ? timeShort.format(dt) : n.timestamp}
                    </span>
                    <span className="font-medium text-ink">{n.actor}</span>
                    <Badge tone="neutral">{statusLabel(n.status)}</Badge>
                    {n.note && <span className="text-ink-muted">— {n.note}</span>}
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </div>
    </Panel>
  );
}

function TimelineEventRow({ event }: { event: SecOpsTimelineEvent }) {
  const dt = parseUtc(event.timestamp);
  const hasMeta = event.metadata && Object.keys(event.metadata).length > 0;

  return (
    <li className="relative rounded-control border border-hairline bg-raised p-3">
      <span
        aria-hidden
        className="absolute -left-[25px] top-4 size-2.5 rounded-full border-2 border-raised bg-accent"
      />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="readout text-sm font-semibold text-ink">{event.event_type}</span>
          <StatusBadge health={severityHealth(event.severity)} label={event.severity} />
          <Badge tone="accent">{event.category}</Badge>
          {event.decision && (
            <StatusBadge
              health={decisionHealth(event.decision)}
              label={decisionLabel(event.decision)}
            />
          )}
        </div>
        <time
          dateTime={dt?.toISOString()}
          title={dt ? timeFull.format(dt) : undefined}
          className="readout text-caption text-ink-muted"
        >
          {dt ? timeShort.format(dt) : event.timestamp}
        </time>
      </div>

      <div className="mt-2 grid gap-1 text-caption text-ink-muted sm:grid-cols-3">
        <div className="truncate">
          <span className="text-ink-faint">Identity: </span>
          <span className="readout text-ink">{event.identity || "—"}</span>
        </div>
        <div className="truncate">
          <span className="text-ink-faint">Resource: </span>
          <span className="readout text-ink">{event.resource || "—"}</span>
        </div>
        <div className="truncate">
          <span className="text-ink-faint">Action: </span>
          <span className="readout text-ink">{event.decision || "recorded"}</span>
          {event.ip_address && <span className="ml-2 text-ink-faint">({event.ip_address})</span>}
        </div>
      </div>

      {hasMeta && (
        <details className="mt-2">
          <summary className="cursor-pointer text-micro font-medium text-ink-muted hover:text-ink">
            Event metadata
          </summary>
          <pre className="mt-1 max-h-48 overflow-auto rounded-control bg-inset p-2 text-micro text-ink-muted whitespace-pre-wrap break-words">
            {JSON.stringify(event.metadata, null, 2)}
          </pre>
        </details>
      )}
    </li>
  );
}
