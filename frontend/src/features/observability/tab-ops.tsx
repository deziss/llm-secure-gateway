import { useQuery } from "@tanstack/react-query";
import { Power, RefreshCw, SlidersHorizontal, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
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

type KindFilter = "all" | "model" | "internal";
const KIND_FILTERS: { value: KindFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "model", label: "Model" },
  { value: "internal", label: "Internal" },
];
/** Traces without a kind are ordinary proxied calls. */
const traceKind = (t: Trace): "model" | "internal" =>
  t.kind === "internal" ? "internal" : "model";

export function TracesTab() {
  const q = useQuery(tracesQuery);
  const [text, setText] = useState("");
  const [status, setStatus] = useState<"all" | "ok" | "throttled" | "server" | "blocked" | "error">(
    "all",
  );
  const [cache, setCache] = useState<"all" | "hit" | "miss">("all");
  const [kind, setKind] = useState<KindFilter>("all");
  const [provider, setProvider] = useState("all");
  const [open, setOpen] = useState<Trace | null>(null);
  const providers = useMemo(() => {
    const set = new Set<string>();
    for (const t of q.data ?? []) {
      if (t.provider) set.add(t.provider);
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [q.data]);
  const rows = useMemo(() => {
    const list = traceFilter(q.data ?? [], { q: text, status, cache, provider });
    return kind === "all" ? list : list.filter((t) => traceKind(t) === kind);
  }, [q.data, text, status, cache, provider, kind]);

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
      sortValue: (t) => t.request_id,
      cell: (t) => <span className="readout truncate">{t.request_id}</span>,
      className: "hidden md:table-cell",
    },
    {
      id: "model",
      header: "Model",
      sortValue: (t) => t.model,
      cell: (t) => (
        <span className="flex items-center gap-1.5">
          <span className="readout truncate">{t.model}</span>
          {t.kind === "internal" && <Badge>internal</Badge>}
        </span>
      ),
    },
    {
      id: "provider",
      header: "Provider",
      sortValue: (t) => t.provider ?? "",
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
      cell: (t) => (
        <span className="readout">
          {fmtFixed(t.cost_usd, 4) === "—" ? "—" : `$${fmtFixed(t.cost_usd, 4)}`}
        </span>
      ),
    },
    {
      id: "cache",
      header: "Cache",
      sortValue: (t) => (t.cache_hit ? 1 : 0),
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
              placeholder="Request, model, provider, error"
            />
          )}
        </Field>
        <Field label="Provider" className="w-40">
          {(p) => (
            <Select {...p} value={provider} onChange={(e) => setProvider(e.target.value)}>
              <option value="all">All</option>
              {providers.map((prov) => (
                <option key={prov} value={prov}>
                  {prov}
                </option>
              ))}
            </Select>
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
        <fieldset className="grid gap-1.5 border-0 p-0">
          <legend className="text-caption font-medium text-ink-muted">Kind</legend>
          <div className="flex items-center gap-1">
            {KIND_FILTERS.map((k) => (
              <Button
                key={k.value}
                size="sm"
                variant={kind === k.value ? "primary" : "secondary"}
                aria-pressed={kind === k.value}
                onClick={() => setKind(k.value)}
              >
                {k.label}
              </Button>
            ))}
          </div>
        </fieldset>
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
          <Stat
            label="Cost"
            value={fmtFixed(t.cost_usd, 4) === "—" ? "—" : `$${fmtFixed(t.cost_usd, 4)}`}
          />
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

export function IntegrationsTab({
  live,
  readOnly = false,
}: {
  live: ObsPayload;
  readOnly?: boolean;
}) {
  const q = useQuery(integrationsQuery);
  const [text, setText] = useState("");
  const [state, setState] = useState("all");
  const [signal, setSignal] = useState("all");
  const gated = q.data?.gated === true || readOnly;
  const { toggle, removeWithConfirm } = useIntegrationActions();
  const [editing, setEditing] = useState<Integration | null>(null);
  const list = useMemo(
    () => filterIntegrations(q.data?.integrations ?? [], { q: text, state, signal }),
    [q.data, text, state, signal],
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
      sortValue: (i) => i.signals.join(", "),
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
      sortValue: (i) => i.error ?? "",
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
                <RowActions
                  actions={[
                    {
                      icon: SlidersHorizontal,
                      label: `Configure ${i.title}`,
                      tone: "accent",
                      onClick: () => setEditing(i),
                    },
                    {
                      icon: Power,
                      label: i.enabled ? `Turn off ${i.title}` : `Turn on ${i.title}`,
                      loading: toggle.isPending && toggle.variables?.name === i.name,
                      onClick: () => toggle.mutate({ name: i.name, enabled: !i.enabled }),
                    },
                    {
                      icon: Trash2,
                      label: `Remove ${i.title}`,
                      tone: "danger",
                      onClick: () => void removeWithConfirm(i),
                    },
                  ]}
                />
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
        <Field label="Signal" className="w-40">
          {(p) => (
            <Select {...p} value={signal} onChange={(e) => setSignal(e.target.value)}>
              <option value="all">All</option>
              <option value="traces">Traces</option>
              <option value="metrics">Metrics</option>
              <option value="logs">Logs</option>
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
        {(live.sinks ?? []).length === 0 ? (
          <EmptyState title="No sinks reporting">
            Turn on an integration to see its sink here.
          </EmptyState>
        ) : (
          <SinksTable sinks={live.sinks ?? []} />
        )}
      </Panel>
    </div>
  );
}

function SinksTable({ sinks }: { sinks: Sink[] }) {
  const [sinkStatus, setSinkStatus] = useState<"all" | "healthy" | "failing">("all");
  const filtered = useMemo(
    () =>
      sinks.filter((s) => {
        if (sinkStatus === "healthy") return !s.last_error;
        if (sinkStatus === "failing") return Boolean(s.last_error);
        return true;
      }),
    [sinks, sinkStatus],
  );
  const cols: Column<Sink>[] = [
    {
      id: "name",
      header: "Sink",
      sortValue: (s) => s.name,
      cell: (s) => <span className="font-semibold">{s.name}</span>,
    },
    {
      id: "source",
      header: "Source",
      sortValue: (s) => (s.superseded ? "env (paused: set in UI)" : (s.source ?? "")),
      cell: (s) => (s.superseded ? "env (paused: set in UI)" : (s.source ?? "—")),
    },
    {
      id: "signals",
      header: "Signals",
      sortValue: (s) => (s.signals ?? []).join(", "),
      cell: (s) => (s.signals ?? []).join(", ") || "—",
    },
    {
      id: "endpoint",
      header: "Endpoint",
      sortValue: (s) => s.endpoint ?? "",
      cell: (s) => (
        <span className="readout block max-w-64 truncate text-caption">{s.endpoint ?? "—"}</span>
      ),
    },
    {
      id: "last_ok",
      header: "Last OK",
      sortValue: (s) => s.last_ok ?? "",
      cell: (s) => <span className="text-caption">{s.last_ok ? fmtAge(s.last_ok) : "—"}</span>,
    },
    {
      id: "last_error",
      header: "Last error",
      sortValue: (s) => s.last_error ?? "",
      cell: (s) => (
        <span className="block max-w-64 truncate text-caption text-down">
          {s.last_error ?? "—"}
        </span>
      ),
    },
    {
      id: "exported",
      header: "Exported",
      align: "right",
      sortValue: (s) => s.exported ?? 0,
      cell: (s) => <span className="readout">{fmtNumber(s.exported)}</span>,
    },
    {
      id: "failed",
      header: "Failed",
      align: "right",
      sortValue: (s) => s.failed ?? 0,
      cell: (s) => <span className="readout">{fmtNumber(s.failed)}</span>,
    },
  ];
  return (
    <DataTable<Sink>
      caption="Export sinks"
      compact
      pageSize={15}
      rows={filtered}
      columns={cols}
      rowKey={(s) => (s.superseded ? `${s.name}-superseded` : s.name)}
      searchLabel="Filter sinks"
      searchText={(s) => `${s.name} ${s.endpoint ?? ""} ${s.last_error ?? ""}`}
      toolbar={
        <Select
          aria-label="Status"
          className="w-36"
          value={sinkStatus}
          onChange={(e) => setSinkStatus(e.target.value as typeof sinkStatus)}
        >
          <option value="all">All statuses</option>
          <option value="healthy">Healthy</option>
          <option value="failing">Failing</option>
        </Select>
      }
      empty={
        <EmptyState title="No sinks match">Clear the filters to see every export sink.</EmptyState>
      }
    />
  );
}
