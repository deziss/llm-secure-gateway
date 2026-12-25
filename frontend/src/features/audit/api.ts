import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";

export type Decision = "allow" | "deny" | "error";

export interface AuditEvent {
  id: number;
  timestamp: string | null;
  event_type: string;
  identity: string | null;
  resource: string | null;
  decision: string;
  ip_address: string | null;
  metadata: Record<string, unknown>;
}

export interface AuditPage {
  total: number;
  skip: number;
  limit: number;
  items: AuditEvent[];
}

export interface AuditFilters {
  q: string;
  event_type: string;
  decision: string;
  hours: number | null;
  hide_allowed_requests: boolean;
  skip: number;
  limit: number;
}

export const auditQuery = (f: AuditFilters) => {
  const p = new URLSearchParams({ skip: String(f.skip), limit: String(f.limit) });
  if (f.q) p.set("q", f.q);
  if (f.event_type) p.set("event_type", f.event_type);
  if (f.decision) p.set("decision", f.decision);
  if (f.hours) p.set("hours", String(f.hours));
  p.set("hide_allowed_requests", String(f.hide_allowed_requests));
  return queryOptions({
    queryKey: ["audit", "list", f],
    queryFn: () => api<AuditPage>(`/admin/audit?${p.toString()}`),
  });
};

export const auditEventTypesQuery = queryOptions({
  queryKey: ["audit", "event-types"],
  queryFn: () => api<string[]>("/admin/audit/event-types"),
  staleTime: 5 * 60_000,
});

/** Admin only. Managers get no banner, because the settings read is refused to them. */
export const auditEnabledQuery = queryOptions({
  queryKey: ["audit", "enabled"],
  queryFn: async () => {
    const rows = await api<{ key: string; value: string }[]>("/admin/settings");
    const row = rows.find((r) => r.key === "ENABLE_AUDIT_DB");
    return String(row?.value ?? "").toLowerCase() === "true";
  },
  retry: false,
});

export type SecOpsIncidentStatus = "open" | "acknowledged" | "resolved" | "false_positive";
export type SecOpsSeverity = "low" | "medium" | "high" | "critical";

export interface SecOpsTimelineEvent {
  timestamp: string;
  ts: number;
  event_type: string;
  category: string;
  severity: SecOpsSeverity | string;
  identity: string;
  owner_id: string;
  run_id: string | null;
  resource: string;
  decision: string;
  ip_address: string | null;
  metadata: Record<string, unknown>;
}

export interface SecOpsIncidentNote {
  timestamp: string;
  actor: string;
  status: SecOpsIncidentStatus;
  note: string | null;
}

export interface SecOpsIncident {
  incident_id: string;
  title: string;
  category: string;
  categories: string[];
  severity: SecOpsSeverity;
  status: SecOpsIncidentStatus;
  owner_id: string;
  correlation_key: string;
  identity: string;
  run_id: string | null;
  ip_address: string | null;
  event_count: number;
  timeline: SecOpsTimelineEvent[];
  created_at: string;
  updated_at: string;
  acknowledged_by: string | null;
  acknowledged_at: string | null;
  resolved_by: string | null;
  resolved_at: string | null;
  notes: SecOpsIncidentNote[];
  notification_count: number;
}

export interface SecOpsSummary {
  window_hours: number;
  generated_at: string;
  total_incidents: number;
  open_incidents: number;
  pending_staged: number;
  by_status: Record<string, number>;
  by_severity: Record<string, number>;
  by_category: Record<string, number>;
  notifications_sent: number;
  notifications_suppressed: number;
}

export interface SecOpsIncidentsPage {
  total: number;
  limit: number;
  offset: number;
  incidents: SecOpsIncident[];
}

export interface SecOpsIncidentFilters {
  status?: string;
  severity?: string;
  category?: string;
  owner_id?: string;
  limit?: number;
  offset?: number;
}

export const secopsSummaryQuery = (hours = 24) =>
  queryOptions({
    queryKey: ["secops", "summary", hours],
    queryFn: () => api<SecOpsSummary>(`/admin/secops/summary?hours=${hours}`),
    refetchInterval: 15_000,
  });

export const secopsIncidentsQuery = (f: SecOpsIncidentFilters = {}) => {
  const p = new URLSearchParams();
  if (f.status) p.set("status", f.status);
  if (f.severity) p.set("severity", f.severity);
  if (f.category) p.set("category", f.category);
  if (f.owner_id) p.set("owner_id", f.owner_id);
  p.set("limit", String(f.limit ?? 50));
  p.set("offset", String(f.offset ?? 0));
  return queryOptions({
    queryKey: ["secops", "incidents", f],
    queryFn: () => api<SecOpsIncidentsPage>(`/admin/secops/incidents?${p.toString()}`),
    refetchInterval: 15_000,
  });
};

export const secopsIncidentDetailQuery = (incidentId: string) =>
  queryOptions({
    queryKey: ["secops", "incident", incidentId],
    queryFn: () => api<SecOpsIncident>(`/admin/secops/incidents/${encodeURIComponent(incidentId)}`),
  });

export function useUpdateIncidentStatus() {
  return useApiMutation(
    ({
      incidentId,
      status,
      note,
    }: {
      incidentId: string;
      status: SecOpsIncidentStatus;
      note?: string;
    }) =>
      api<SecOpsIncident>(`/admin/secops/incidents/${encodeURIComponent(incidentId)}`, {
        method: "PATCH",
        body: note?.trim() ? { status, note: note.trim() } : { status },
      }),
    {
      success: (_res, vars) => `Incident marked ${vars.status.replace("_", " ")}`,
      invalidate: [["secops"], ["audit"]],
    },
  );
}
