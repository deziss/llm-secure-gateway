import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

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
