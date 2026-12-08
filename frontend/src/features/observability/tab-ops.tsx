import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { type Health, StatusBadge } from "@/components/ui/status";
import { cn } from "@/lib/cn";
import { fmtAge, fmtNumber, parseUtc } from "@/lib/format";
import { integrationsQuery, tracesQuery } from "./api";
import { dashOr, fmtFixed } from "./fmt";
import { IntegrationDialog, useIntegrationActions } from "./integration-admin";
import { filterIntegrations, integrationState, traceBucket, traceFilter } from "./logic";
import type { Integration, ObsPayload, Sink, Trace } from "./types";

const timeFmt = (iso: string) => parseUtc(iso)?.toLocaleTimeString() ?? "—";
const statusHealth = (code: number): Health =>
  code >= 500 ? "down" : code === 429 || code >= 400 ? "warn" : "ok";

export function TracesTab() {
  const q = useQuery(tracesQuery);
  const [text, setText] = useState("");
  const [status, setStatus] = useState<"all" | "ok" | "throttled" | "server" | "blocked" | "error">(
    "all",
  );
  const [cache, setCache] = useState<"all" | "hit" | "miss">("all");
  const [open, setOpen] = useState<Trace | null>(null);
  const rows = useMemo(
    () => traceFilter(q.data ?? [], { q: text, status, cache }),
    [q.data, text, status, cache],
  );

  const cols: Column<Trace>[] = [
    {
      id: "ts",
      header: "Time",
      sortValue: (t) => t.timestamp,
      cell: (t) => <span className="readout">{timeFmt(t.timestamp)}</span>,
    },
    {
      id: "id",
      header: "Request",
      cell: (t) => <span className="readout truncate">{t.request_id}</span>,
      className: "hidden md:table-cell",
    },
    {
      id: "model",
      header: "Model",
      sortValue: (t) => t.model,
      cell: (t) => <span className="readout truncate">{t.model}</span>,
    },
    {
      id: "provider",
      header: "Provider",
      className: "hidden lg:table-cell",
      cell: (t) => t.provider ?? "—",
    },
    {
      id: "status",
      header: "Status",
      sortValue: (t) => t.status_code,
      cell: (t) => (
        <StatusBadge
          health={statusHealth(t.status_code)}
          label={`${t.status_code}${t.error_type ? ` · ${t.error_type}` : ""}`}
        />
      ),
    },
    {
      id: "ttft",
      header: "TTFT",
      align: "right",
      sortValue: (t) => t.ttft_ms ?? 0,
      cell: (t) => (
        <span className="readout">
          {t.ttft_ms == null ? "—" : `${fmtNumber(Math.round(t.ttft_ms))} ms`}
        </span>
      ),
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      sortValue: (t) => t.duration_ms,
      cell: (t) => <span className="readout">{fmtNumber(Math.round(t.duration_ms))} ms</span>,
    },
    {
      id: "tokens",
      header: "Tokens",
      align: "right",
      sortValue: (t) => t.total_tokens,
      cell: (t) => <span className="readout">{fmtNumber(t.total_tokens)}</span>,
    },
    {
      id: "cost",
      header: "Cost",
      align: "right",
      sortValue: (t) => t.cost_usd,
      cell: (t) => <span className="readout">${t.cost_usd.toFixed(4)}</span>,
    },
    {
      id: "cache",
      header: "Cache",
      cell: (t) => (t.cache_hit ? "hit" : "miss"),
      className: "hidden md:table-cell",
    },
  ];

  return (
    <>
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Search traces" className="min-w-56 flex-1">
          {(p) => (
            <Input
              {...p}
              type="search"
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="Request, model, provider"
            />
          )}
        </Field>
        <Field label="Status" className="w-40">
          {(p) => (
            <Select
              {...p}
              value={status}
              onChange={(e) => setStatus(e.target.value as typeof status)}
            >
              <option value="all">All</option>
              <option value="ok">OK (2xx)</option>
              <option value="throttled">Throttled (429)</option>
              <option value="server">Server error (5xx)</option>
              <option value="blocked">Blocked</option>
              <option value="error">Other error</option>
            </Select>
          )}
        </Field>
        <Field label="Cache" className="w-36">
          {(p) => (
            <Select {...p} value={cache} onChange={(e) => setCache(e.target.value as typeof cache)}>
              <option value="all">All</option>
              <option value="hit">Hit</option>
              <option value="miss">Miss</option>
            </Select>
          )}
        </Field>
        <Button
          variant="secondary"
          size="md"
          onClick={() => void q.refetch()}
          loading={q.isFetching}
        >
          <RefreshCw className="size-4" aria-hidden /> Refresh
        </Button>
      </div>
      <DataTable<Trace>
        caption="Live request traces"
        rows={rows}
        columns={cols}
        rowKey={(t) => `${t.request_id}-${t.timestamp}`}
        initialSort={{ id: "ts", desc: true }}
        pageSize={50}
        onRowClick={setOpen}
        loading={q.isLoading}
        empty={
          <EmptyState title={q.data?.length ? "No traces match these filters" : "No traces yet"}>
            Traces are kept in memory for the most recent requests. Send a request through the
            gateway to see one here.
          </EmptyState>
        }
      />
      {open && <TraceDialog trace={open} onClose={() => setOpen(null)} />}
    </>
  );
}

function TraceDialog({ trace: t, onClose }: { trace: Trace; onClose: () => void }) {
  const phases = Object.entries(t.phases ?? {});
  const total = Math.max(t.duration_ms, ...phases.map(([, ms]) => ms), 1);
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      size="lg"
      title={t.model}
      description={`${t.request_id} · ${timeFmt(t.timestamp)}`}
    >
      <div className="space-y-4">
        <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Stat label="Status" value={`${t.status_code}`} />
          <Stat label="Duration" value={`${fmtFixed(t.duration_ms, 0)} ms`} />
          <Stat label="TTFT" value={t.ttft_ms == null ? "—" : `${fmtFixed(t.ttft_ms, 0)} ms`} />
          <Stat label="Cache" value={t.cache_hit ? "hit" : "miss"} />
          <Stat label="Input tokens" value={fmtNumber(t.input_tokens)} />
          <Stat label="Output tokens" value={fmtNumber(t.output_tokens)} />
          <Stat label="Total tokens" value={fmtNumber(t.total_tokens)} />
          <Stat label="Cost" value={`$${t.cost_usd.toFixed(4)}`} />
        </dl>
        <p className="text-sm text-ink-muted">
          Bucket: {traceBucket(t)}
          {t.error_type ? ` · error ${t.error_type}` : ""} · provider {dashOr(t.provider)}
        </p>
        <div>
          <h3 className="mb-2 text-sm font-semibold text-ink">Phases</h3>
          {phases.length === 0 ? (
            <p className="text-sm text-ink-muted">
              No phase timings were recorded for this request.
            </p>
          ) : (
            <ul className="space-y-2">
              {phases.map(([name, ms]) => (
                <li
                  key={name}
                  className="grid grid-cols-[9rem_1fr_6rem] items-center gap-3 text-sm"
                >
                  <span className="truncate text-ink-muted">{name}</span>
                  <span
                    className="h-2 bg-cell"
                    role="img"
                    aria-label={`${name} ${Math.round(ms)} ms`}
                  >
                    <span
                      className={cn("block h-full bg-accent")}
                      style={{ width: `${Math.min(100, (ms / total) * 100)}%` }}
                    />
                  </span>
                  <span className="readout text-right">{fmtFixed(ms, 1)} ms</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </Dialog>
  );
}

export function IntegrationsTab({ live }: { live: ObsPayload }) {
  const q = useQuery(integrationsQuery);
  const [text, setText] = useState("");
  const [state, setState] = useState("all");
  const gated = q.data?.gated === true;
  const { toggle, removeWithConfirm } = useIntegrationActions();
  const [editing, setEditing] = useState<Integration | null>(null);
  const list = useMemo(
    () => filterIntegrations(q.data?.integrations ?? [], { q: text, state }),
    [q.data, text, state],
  );

  const cols: Column<Integration>[] = [
    {
      id: "name",
      header: "Integration",
      sortValue: (i) => i.title,
      cell: (i) => (
        <>
          <p className="font-semibold text-ink">{i.title}</p>
          <p className="text-caption text-ink-muted">{i.description}</p>
        </>
      ),
    },
    {
      id: "signals",
      header: "Signals",
      className: "hidden md:table-cell",
      cell: (i) => i.signals.join(", "),
    },
    {
      id: "state",
      header: "State",
      sortValue: (i) => integrationState(i),
      cell: (i) => {
        const s = integrationState(i);
        const map = {
          active: { h: "ok" as const, l: "Active" },
          failing: { h: "down" as const, l: "Failing" },
          off: { h: "idle" as const, l: "Off" },
          "not-configured": { h: "unknown" as const, l: "Not configured" },
        }[s];
        return <StatusBadge health={map.h} label={map.l} />;
      },
    },
    {
      id: "error",
      header: "Last error",
      className: "hidden lg:table-cell",
      cell: (i) => <span className="text-caption text-down">{i.error ?? "—"}</span>,
    },
    ...(gated
      ? []
      : [
          {
            id: "actions",
            header: <span className="sr-only">Actions</span>,
            align: "right" as const,
            cell: (i: Integration) =>
              i.builtin ? (
                <span className="text-caption text-ink-muted">Set by environment</span>
              ) : (
                <div className="flex flex-wrap justify-end gap-1">
                  <Button size="sm" variant="secondary" onClick={() => setEditing(i)}>
                    Configure
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={toggle.isPending && toggle.variables?.name === i.name}
                    onClick={() => toggle.mutate({ name: i.name, enabled: !i.enabled })}
                  >
                    {i.enabled ? "Turn off" : "Turn on"}
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => void removeWithConfirm(i)}>
                    Remove
                  </Button>
                </div>
              ),
          },
        ]),
  ];

  return (
    <div className="space-y-4">
      {gated && (
        <p className="rounded-control border border-hairline bg-inset px-3 py-2 text-sm text-ink-muted">
          Export integrations require a paid plan. The Prometheus scrape endpoint stays available.
        </p>
      )}
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Search integrations" className="min-w-56 flex-1">
          {(p) => (
            <Input {...p} type="search" value={text} onChange={(e) => setText(e.target.value)} />
          )}
        </Field>
        <Field label="State" className="w-52">
          {(p) => (
            <Select {...p} value={state} onChange={(e) => setState(e.target.value)}>
              <option value="all">All</option>
              <option value="active">Active</option>
              <option value="failing">Failing</option>
              <option value="off">Configured but off</option>
              <option value="not-configured">Not configured</option>
            </Select>
          )}
        </Field>
      </div>
      <DataTable<Integration>
        caption="Integrations"
        rows={list}
        columns={cols}
        rowKey={(i) => i.name}
        loading={q.isLoading}
        empty={
          <EmptyState title="No integrations match">
            Clear the filters to see every export target.
          </EmptyState>
        }
      />
      {editing && <IntegrationDialog integration={editing} onClose={() => setEditing(null)} />}
      {editing && <IntegrationDialog integration={editing} onClose={() => setEditing(null)} />}
      {(q.data?.integrations ?? []).find((i) => i.name === "prometheus")?.scrape_config && (
        <Panel>
          <PanelHeader
            title="Prometheus scrape config"
            description="Add this job to prometheus.yml. Replace the host."
          />
          <pre className="overflow-x-auto p-4 text-caption">
            {(q.data?.integrations ?? []).find((i) => i.name === "prometheus")?.scrape_config}
          </pre>
        </Panel>
      )}
      <Panel>
        <PanelHeader
          title="Export sinks"
          description="Where traces and metrics are sent, and whether the last export worked."
        />
        {live.sinks.length === 0 ? (
          <EmptyState title="No sinks reporting">
            Turn on an integration to see its sink here.
          </EmptyState>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[48rem] text-sm">
              <caption className="sr-only">Export sinks</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-4 [&>th]:py-2.5">
                  <th scope="col">Sink</th>
                  <th scope="col">Source</th>
                  <th scope="col">Signals</th>
                  <th scope="col">Endpoint</th>
                  <th scope="col">Last OK</th>
                  <th scope="col">Last error</th>
                  <th scope="col" className="text-right">
                    Exported
                  </th>
                  <th scope="col" className="text-right">
                    Failed
                  </th>
                </tr>
              </thead>
              <tbody>
                {live.sinks.map((s) => (
                  <SinkRow key={s.name} s={s} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </div>
  );
}

function SinkRow({ s }: { s: Sink }) {
  return (
    <tr className="border-t border-hairline [&>td]:px-4 [&>td]:py-2.5">
      <td className="font-semibold">{s.name}</td>
      <td>{s.superseded ? "env (paused: set in UI)" : (s.source ?? "—")}</td>
      <td>{(s.signals ?? []).join(", ") || "—"}</td>
      <td className="readout max-w-64 truncate text-caption">{s.endpoint ?? "—"}</td>
      <td className="text-caption">{s.last_ok ? fmtAge(s.last_ok) : "—"}</td>
      <td className="max-w-64 truncate text-caption text-down">{s.last_error ?? "—"}</td>
      <td className="readout text-right">{fmtNumber(s.exported)}</td>
      <td className="readout text-right">{fmtNumber(s.failed)}</td>
    </tr>
  );
}
