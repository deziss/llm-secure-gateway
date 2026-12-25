import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { ChevronLeft, ChevronRight, RefreshCw, TriangleAlert } from "lucide-react";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Checkbox, Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status";
import { Tabs } from "@/components/ui/tabs";
import { ApiError } from "@/lib/errors";
import { parseUtc } from "@/lib/format";
import {
  type AuditEvent,
  auditEnabledQuery,
  auditEventTypesQuery,
  auditQuery,
  secopsSummaryQuery,
} from "./api";
import {
  DECISION_OPTIONS,
  decisionHealth,
  decisionLabel,
  HOUR_OPTIONS,
  hoursFor,
  metaSummary,
  PAGE_SIZE,
  rangeLabel,
} from "./audit-logic";
import { SecOpsPanel } from "./secops-panel";

const route = getRouteApi("/_admin/audit");
const timeShort = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });
const timeFull = new Intl.DateTimeFormat(undefined, { dateStyle: "full", timeStyle: "long" });

export function AuditPage() {
  const search = route.useSearch();
  const navigate = route.useNavigate();
  const [text, setText] = useState(search.q);

  // Debounce the search box into the URL (300 ms).
  useEffect(() => {
    if (text === search.q) return;
    const t = setTimeout(() => {
      navigate({ search: (prev) => ({ ...prev, q: text, page: 0 }), replace: true });
    }, 300);
    return () => clearTimeout(t);
  }, [text, search.q, navigate]);

  const filters = {
    q: search.q.trim(),
    event_type: search.event,
    decision: search.decision,
    hours: hoursFor(search.hours),
    hide_allowed_requests: !search.routine,
    skip: search.page * PAGE_SIZE,
    limit: PAGE_SIZE,
  };
  const list = useQuery({
    ...auditQuery(filters),
    placeholderData: keepPreviousData,
    enabled: search.tab === "log",
  });
  const types = useQuery({ ...auditEventTypesQuery, enabled: search.tab === "log" });
  const enabled = useQuery({ ...auditEnabledQuery, enabled: search.tab === "log" });
  const secopsSummary = useQuery(secopsSummaryQuery(24));

  const set = (patch: Partial<typeof search>) =>
    navigate({ search: (prev) => ({ ...prev, ...patch }), replace: true });

  const columns: Column<AuditEvent>[] = [
    {
      id: "when",
      header: "When",
      sortValue: (e) => e.timestamp ?? "",
      cell: (e) => {
        const d = parseUtc(e.timestamp);
        return (
          <time
            dateTime={d?.toISOString()}
            title={d ? timeFull.format(d) : undefined}
            className="readout whitespace-nowrap text-caption text-ink-muted"
          >
            {d ? timeShort.format(d) : "—"}
          </time>
        );
      },
    },
    {
      id: "event",
      header: "Event",
      sortValue: (e) => e.event_type,
      cell: (e) => (
        <span className="readout text-caption font-semibold text-ink">{e.event_type}</span>
      ),
    },
    {
      id: "identity",
      header: "Identity",
      sortValue: (e) => e.identity ?? e.ip_address ?? "",
      cell: (e) => (
        <div className="min-w-0">
          <p className="truncate text-sm text-ink">{e.identity ?? "—"}</p>
          {e.ip_address && <p className="readout text-micro text-ink-faint">{e.ip_address}</p>}
        </div>
      ),
    },
    {
      id: "resource",
      header: "Resource",
      sortValue: (e) => e.resource ?? "",
      className: "hidden md:table-cell",
      cell: (e) => (
        <span className="readout block max-w-xs truncate text-caption text-ink-muted">
          {e.resource ?? "—"}
        </span>
      ),
    },
    {
      id: "decision",
      header: "Decision",
      sortValue: (e) => e.decision,
      cell: (e) => (
        <StatusBadge health={decisionHealth(e.decision)} label={decisionLabel(e.decision)} />
      ),
    },
    {
      id: "details",
      header: "Details",
      sortValue: (e) => metaSummary(e.metadata).head,
      className: "hidden lg:table-cell",
      cell: (e) => <EventDetails meta={e.metadata} />,
    },
  ];

  const total = list.data?.total ?? 0;
  const shown = list.data?.items.length ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const failed = list.error;

  return (
    <Page>
      <PageHeader
        title="Audit & SecOps"
        description="Audit event trail and correlated AI security incident timelines."
        actions={
          search.tab === "log" ? (
            <Button onClick={() => list.refetch()} loading={list.isFetching && !list.isPending}>
              <RefreshCw aria-hidden /> Refresh
            </Button>
          ) : undefined
        }
      />

      <Tabs
        value={search.tab}
        onValueChange={(tab) => set({ tab })}
        tabs={[
          { value: "log" as const, label: "Audit log" },
          {
            value: "secops" as const,
            label: "SecOps incidents",
            count: secopsSummary.data?.open_incidents,
          },
        ]}
        label="Audit sections"
      />

      {search.tab === "secops" ? (
        <div role="tabpanel" aria-label="SecOps incidents">
          <SecOpsPanel />
        </div>
      ) : (
        <div role="tabpanel" aria-label="Audit log" className="space-y-4">
          {enabled.data === false && (
            <div
              role="status"
              className="rounded-panel border border-warn/40 bg-warn-soft p-4 text-sm text-ink"
            >
              <p className="font-semibold">Audit logging is off</p>
              <p className="mt-1 text-ink-muted">
                Events are not being saved. Turn on ENABLE_AUDIT_DB under{" "}
                <a href="/settings?tab=compliance" className="font-medium text-accent-fg underline">
                  Settings, Compliance
                </a>
                .
              </p>
            </div>
          )}

          <Panel>
            <form
              aria-label="Filter audit events"
              onSubmit={(e) => e.preventDefault()}
              className="grid gap-3 border-b border-hairline p-4 md:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))] md:items-start"
            >
              <Field label="Search" hint="Identity, resource or IP.">
                {(p) => (
                  <Input
                    {...p}
                    type="search"
                    value={text}
                    onChange={(e) => setText(e.target.value)}
                    maxLength={200}
                    placeholder="Search events"
                  />
                )}
              </Field>
              <Field label="Event">
                {(p) => (
                  <Select
                    {...p}
                    value={search.event}
                    onChange={(e) => set({ event: e.target.value, page: 0 })}
                  >
                    <option value="">All events</option>
                    {(types.data ?? []).map((t) => (
                      <option key={t} value={t}>
                        {t}
                      </option>
                    ))}
                    {search.event && !(types.data ?? []).includes(search.event) && (
                      <option value={search.event}>{search.event}</option>
                    )}
                  </Select>
                )}
              </Field>
              <Field label="Decision">
                {(p) => (
                  <Select
                    {...p}
                    value={search.decision}
                    onChange={(e) =>
                      set({ decision: e.target.value as typeof search.decision, page: 0 })
                    }
                  >
                    {DECISION_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>
              <Field label="Time">
                {(p) => (
                  <Select
                    {...p}
                    value={search.hours}
                    onChange={(e) => set({ hours: e.target.value as typeof search.hours, page: 0 })}
                  >
                    {HOUR_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>
              <div className="flex items-center justify-between gap-3 md:col-span-4">
                <Checkbox
                  label="Include routine allowed requests"
                  checked={search.routine}
                  onChange={(e) => set({ routine: e.target.checked, page: 0 })}
                />
                {(search.q ||
                  search.event ||
                  search.decision ||
                  search.routine ||
                  search.hours !== "24h") && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      setText("");
                      set({
                        q: "",
                        event: "",
                        decision: "",
                        hours: "24h",
                        routine: false,
                        page: 0,
                      });
                    }}
                  >
                    Clear filters
                  </Button>
                )}
              </div>
            </form>

            {failed ? (
              <div role="alert" className="flex flex-wrap items-center gap-3 p-6 text-sm">
                <TriangleAlert className="size-4 text-down" aria-hidden />
                <span className="text-ink">
                  Couldn't load audit events (
                  {failed instanceof ApiError ? failed.message : "network error"}).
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
                caption="Audit events"
                rows={list.data?.items}
                rowKey={(e) => String(e.id)}
                columns={columns}
                pageSize={PAGE_SIZE}
                empty={
                  <EmptyState title="No audit events match these filters.">
                    Widen the time range, or tick "Include routine allowed requests".
                  </EmptyState>
                }
              />
            )}

            {!failed && total > 0 && (
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline px-4 py-2 text-caption text-ink-muted">
                <span className="readout">{rangeLabel(search.page * PAGE_SIZE, shown, total)}</span>
                <div className="flex gap-1">
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={search.page <= 0}
                    onClick={() => set({ page: search.page - 1 })}
                  >
                    <ChevronLeft aria-hidden /> Newer
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={search.page >= pages - 1}
                    onClick={() => set({ page: search.page + 1 })}
                  >
                    Older <ChevronRight aria-hidden />
                  </Button>
                </div>
              </div>
            )}
          </Panel>
        </div>
      )}
    </Page>
  );
}

function EventDetails({ meta }: { meta: Record<string, unknown> }) {
  const { head, more } = metaSummary(meta);
  if (!head) return <span className="text-caption text-ink-faint">—</span>;
  return (
    <details className="group max-w-md">
      <summary className="cursor-pointer text-caption text-ink-muted hover:text-ink">
        {head}
        {more && " …"}
      </summary>
      <pre className="mt-1 max-h-64 overflow-auto rounded-control bg-inset p-2 text-micro whitespace-pre-wrap break-words text-ink-muted">
        {JSON.stringify(meta, null, 2)}
      </pre>
    </details>
  );
}
