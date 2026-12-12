import { Search } from "lucide-react";
import { type ReactNode, useMemo, useState } from "react";
import { type Column, DataTable, Pager } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { atLeast, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { fmtAge, parseUtc } from "@/lib/format";
import { fmtBytes, fmtFixed, fmtMiB, fmtPctOr, fmtUptime } from "./fmt";
import { GpuHostAdmin, NodeHostAdmin } from "./host-admin";
import type {
  GpuDevice,
  GpuHost,
  GpuProcess,
  NodeContainer,
  NodeHost,
  ObsGroup,
  ObsPayload,
} from "./types";

const num = (v: number | null | undefined, digits = 0) =>
  v == null || !Number.isFinite(v)
    ? "—"
    : v.toLocaleString(undefined, { maximumFractionDigits: digits });

/** Fresh within 30 s, stale after, and the agent's own error when it failed. */
export function Freshness({
  host,
}: {
  host: { status?: string; error?: string | null; fetched_at?: string | null; enabled?: boolean };
}) {
  const at = parseUtc(host.fetched_at)?.getTime();
  const age = at ? (Date.now() - at) / 1000 : null;
  if (host.enabled === false) return <Pill tone="muted">disabled</Pill>;
  // Not polled: the plan's GPU host quota is used up by older hosts.
  if (host.status === "plan_limit") return <Pill tone="warn">over plan limit</Pill>;
  if (host.status && host.status !== "ok")
    return (
      <Pill tone="down">
        {host.status}
        {host.fetched_at ? ` · ${fmtAge(host.fetched_at)}` : ""}
      </Pill>
    );
  if (age == null) return <Pill tone="muted">no data yet</Pill>;
  if (age > 30) return <Pill tone="warn">stale · {fmtAge(host.fetched_at)}</Pill>;
  return <Pill tone="ok">fresh · {fmtAge(host.fetched_at)}</Pill>;
}

function Pill({ tone, children }: { tone: "ok" | "warn" | "down" | "muted"; children: ReactNode }) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-control px-1.5 py-0.5 text-micro font-semibold",
        tone === "ok" && "bg-ok-soft text-ok",
        tone === "warn" && "bg-warn-soft text-warn",
        tone === "down" && "bg-down-soft text-down",
        tone === "muted" && "bg-inset text-ink-muted",
      )}
    >
      {children}
    </span>
  );
}

const VIEW_KEY = "obs.groupsView";

const GROUPS_CARD_PAGE_SIZE = 16;

function hostMatchesStatus(
  host: { enabled?: boolean; status?: string },
  status: "all" | "ok" | "error" | "disabled",
): boolean {
  if (status === "all") return true;
  if (status === "disabled") return host.enabled === false;
  if (host.enabled === false) return false;
  if (status === "ok") return !host.status || host.status === "ok";
  return Boolean(host.status && host.status !== "ok");
}

function groupHasActiveTraffic(g: ObsGroup): boolean {
  return (
    g.totals.rps_60s > 0 ||
    g.totals.generating > 0 ||
    g.instances.some((i) => i.has_traffic || i.rps_60s > 0 || (i.generating ?? 0) > 0)
  );
}

function groupHasQueuedTraffic(g: ObsGroup): boolean {
  return (
    (g.totals.server_waiting ?? g.totals.waiting) > 0 ||
    g.instances.some((i) => (i.server_waiting ?? i.waiting ?? 0) > 0)
  );
}

export function GroupsTab({ live }: { live: ObsPayload }) {
  const [view, setView] = useState<"cards" | "list">(() =>
    localStorage.getItem(VIEW_KEY) === "list" ? "list" : "cards",
  );
  const [cardPage, setCardPage] = useState(0);
  const [cardQuery, setCardQuery] = useState("");
  const [serverFilter, setServerFilter] = useState("");
  const [trafficFilter, setTrafficFilter] = useState<"all" | "active" | "queued">("all");

  const servers = useMemo(
    () => Array.from(new Set(live.groups.flatMap((g) => g.instances.map((i) => i.server)))).sort(),
    [live.groups],
  );

  const filteredBase = useMemo(
    () =>
      live.groups.filter((g) => {
        if (serverFilter && !g.instances.some((i) => i.server === serverFilter)) return false;
        if (trafficFilter === "active" && !groupHasActiveTraffic(g)) return false;
        if (trafficFilter === "queued" && !groupHasQueuedTraffic(g)) return false;
        return true;
      }),
    [live.groups, serverFilter, trafficFilter],
  );

  const cardGroups = useMemo(() => {
    const needle = cardQuery.trim().toLowerCase();
    if (!needle) return filteredBase;
    return filteredBase.filter((g) =>
      `${g.group} ${g.instances.map((i) => `${i.model} ${i.server}`).join(" ")}`
        .toLowerCase()
        .includes(needle),
    );
  }, [filteredBase, cardQuery]);

  const pick = (v: "cards" | "list") => {
    setView(v);
    try {
      localStorage.setItem(VIEW_KEY, v);
    } catch {
      /* storage blocked: the toggle still works for this view */
    }
  };
  const toggle = (
    <Segmented
      label="Groups view"
      value={view}
      options={[
        { value: "cards", label: "Cards" },
        { value: "list", label: "List" },
      ]}
      onChange={pick}
    />
  );
  const filterControls = (
    <>
      <Select
        aria-label="Filter by server"
        className="w-40"
        value={serverFilter}
        onChange={(e) => {
          setServerFilter(e.target.value);
          setCardPage(0);
        }}
      >
        <option value="">All servers</option>
        {servers.map((s) => (
          <option key={s} value={s}>
            {s}
          </option>
        ))}
      </Select>
      <Select
        aria-label="Filter by traffic"
        className="w-36"
        value={trafficFilter}
        onChange={(e) => {
          setTrafficFilter(e.target.value as "all" | "active" | "queued");
          setCardPage(0);
        }}
      >
        <option value="all">All traffic</option>
        <option value="active">Active</option>
        <option value="queued">Queued</option>
      </Select>
    </>
  );

  if (!live.groups.length) {
    return (
      <EmptyState title="No model groups yet">
        Groups appear once models are scraped from a model server.
      </EmptyState>
    );
  }
  if (view === "cards") {
    const pages = Math.max(1, Math.ceil(cardGroups.length / GROUPS_CARD_PAGE_SIZE));
    const current = Math.min(cardPage, pages - 1);
    const slice = cardGroups.slice(
      current * GROUPS_CARD_PAGE_SIZE,
      (current + 1) * GROUPS_CARD_PAGE_SIZE,
    );
    return (
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative w-full max-w-xs sm:w-56">
              <Search
                aria-hidden
                className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-faint"
              />
              <Input
                type="search"
                aria-label="Filter groups"
                placeholder="Filter groups"
                value={cardQuery}
                onChange={(e) => {
                  setCardQuery(e.target.value);
                  setCardPage(0);
                }}
                className="pl-8"
              />
            </div>
            {filterControls}
          </div>
          {toggle}
        </div>
        {cardGroups.length === 0 ? (
          <EmptyState title="No matching groups">Adjust the search or filters.</EmptyState>
        ) : (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            {slice.map((g) => (
              <CompactGroupCard key={g.group} g={g} />
            ))}
          </div>
        )}
        {pages > 1 && (
          <div className="rounded-panel border border-hairline bg-raised">
            <Pager page={current} pages={pages} total={cardGroups.length} onPage={setCardPage} />
          </div>
        )}
      </div>
    );
  }
  const cols: Column<ObsGroup>[] = [
    {
      id: "group",
      header: "Group",
      sortValue: (g) => g.group,
      cell: (g) => (
        <>
          <p className="font-semibold text-ink">{g.group}</p>
          <p className="readout truncate text-caption text-ink-muted">
            {g.instances.map((i) => `${i.model} @ ${i.server}`).join(", ")}
          </p>
        </>
      ),
    },
    {
      id: "instances",
      header: "Instances",
      align: "right",
      sortValue: (g) => g.totals.instance_count,
      cell: (g) => <span className="readout">{num(g.totals.instance_count)}</span>,
    },
    {
      id: "gpus",
      header: "GPUs",
      align: "right",
      sortValue: (g) => g.totals.gpu_count,
      cell: (g) => <span className="readout">{num(g.totals.gpu_count)}</span>,
    },
    {
      id: "vram",
      header: "VRAM used / total",
      align: "right",
      className: "hidden md:table-cell",
      sortValue: (g) => g.totals.vram_pct ?? 0,
      cell: (g) => (
        <span className="readout">
          {g.totals.vram_total_mib == null
            ? "—"
            : `${fmtMiB(g.totals.vram_used_mib)} / ${fmtMiB(g.totals.vram_total_mib)}`}
        </span>
      ),
    },
    {
      id: "util",
      header: "GPU util",
      align: "right",
      sortValue: (g) => g.totals.gpu_util_avg_pct ?? 0,
      cell: (g) => <span className="readout">{fmtPctOr(g.totals.gpu_util_avg_pct)}</span>,
    },
    {
      id: "rps",
      header: "RPS",
      align: "right",
      sortValue: (g) => g.totals.rps_60s,
      cell: (g) => <span className="readout">{fmtFixed(g.totals.rps_60s, 2)}</span>,
    },
    {
      id: "tok",
      header: "Tok/s",
      align: "right",
      sortValue: (g) => g.totals.tok_s,
      cell: (g) => <span className="readout">{fmtFixed(g.totals.tok_s, 1)}</span>,
    },
    {
      id: "queue",
      header: "Queue",
      align: "right",
      sortValue: (g) => g.totals.server_waiting ?? g.totals.waiting,
      cell: (g) => (
        <span className="readout">{num(g.totals.server_waiting ?? g.totals.waiting)}</span>
      ),
    },
  ];
  return (
    <div className="space-y-3">
      <div className="flex justify-end">{toggle}</div>
      <DataTable<ObsGroup>
        caption="Model groups"
        rows={filteredBase}
        columns={cols}
        rowKey={(g) => g.group}
        searchText={(g) =>
          `${g.group} ${g.instances.map((i) => `${i.model} ${i.server}`).join(" ")}`
        }
        searchLabel="Filter groups"
        toolbar={filterControls}
        empty={<EmptyState title="No matching groups">Adjust the search or filters.</EmptyState>}
      />
    </div>
  );
}

function CompactGroupCard({ g }: { g: ObsGroup }) {
  const queue = g.totals.server_waiting ?? g.totals.waiting;
  const vramPct =
    g.totals.vram_total_mib && g.totals.vram_used_mib != null
      ? Math.min(100, Math.round((g.totals.vram_used_mib / g.totals.vram_total_mib) * 100))
      : null;
  const vramText =
    g.totals.vram_total_mib == null
      ? "—"
      : `${fmtMiB(g.totals.vram_used_mib)} / ${fmtMiB(g.totals.vram_total_mib)}`;

  return (
    <Panel className="flex flex-col border border-hairline">
      <header className="flex items-center justify-between gap-2 border-b border-hairline px-3 py-2">
        <h3 className="readout min-w-0 truncate text-sm font-semibold text-ink" title={g.group}>
          {g.group}
        </h3>
        <Badge className="shrink-0">
          {g.totals.instance_count} inst · {g.totals.gpu_count} GPU
        </Badge>
      </header>
      <dl className="grid grid-cols-3 gap-x-2 gap-y-2 px-3 py-2.5">
        <div className="min-w-0">
          <dt className="sign text-micro text-ink-muted">RPS</dt>
          <dd className="readout text-sm font-bold text-ink">{fmtFixed(g.totals.rps_60s, 2)}</dd>
        </div>
        <div className="min-w-0">
          <dt className="sign text-micro text-ink-muted">Tok/s</dt>
          <dd className="readout text-sm font-bold text-ink">{fmtFixed(g.totals.tok_s, 1)}</dd>
        </div>
        <div className="min-w-0">
          <dt className="sign text-micro text-ink-muted">Queue</dt>
          <dd className="readout text-sm font-bold text-ink">{num(queue)}</dd>
        </div>
        <div className="min-w-0">
          <dt className="sign text-micro text-ink-muted">GPU util</dt>
          <dd className="readout text-sm font-bold text-ink">
            {fmtPctOr(g.totals.gpu_util_avg_pct)}
          </dd>
        </div>
        <div className="col-span-2 min-w-0">
          <div className="flex items-baseline justify-between gap-1">
            <dt className="sign text-micro text-ink-muted">VRAM</dt>
            {vramPct != null && (
              <span className="readout text-micro text-ink-muted">{vramPct}%</span>
            )}
          </div>
          <dd className="readout truncate text-xs font-bold text-ink" title={vramText}>
            {vramText}
          </dd>
          {vramPct != null && (
            <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-inset">
              <div
                className={cn("h-full transition-all", vramPct >= 90 ? "bg-warn" : "bg-accent")}
                style={{ width: `${vramPct}%` }}
              />
            </div>
          )}
        </div>
      </dl>
      <ul className="mt-auto divide-y divide-hairline border-t border-hairline bg-inset/30">
        {g.instances.map((i) => (
          <li
            key={`${i.server}/${i.model}`}
            className="flex items-center justify-between gap-2 px-3 py-1.5 text-xs"
            title={i.gpu_note ?? undefined}
          >
            <span className="readout min-w-0 truncate text-ink">
              {i.model} <span className="text-ink-muted">@ {i.server}</span>
            </span>
            {i.gpu_note && (
              <span className="shrink-0 truncate max-w-32 text-micro text-ink-muted">
                {i.gpu_note}
              </span>
            )}
          </li>
        ))}
      </ul>
    </Panel>
  );
}

export function GpusTab({ live, showAdmin = true }: { live: ObsPayload; showAdmin?: boolean }) {
  const isAdmin = atLeast(useUIContext(), "admin");
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "ok" | "error" | "disabled">("all");

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return live.gpus.filter((h) => {
      if (!hostMatchesStatus(h, statusFilter)) return false;
      if (!needle) return true;
      const haystack = [
        h.name,
        h.source,
        h.url,
        h.error ?? "",
        ...h.gpus.flatMap((g) => [
          g.index == null ? "" : `gpu${g.index}`,
          ...(g.processes ?? []).flatMap((pr) => [
            pr.pid == null ? "" : String(pr.pid),
            pr.name ?? "",
            pr.engine ?? "",
            pr.model_hint ?? "",
            ...(pr.engine_models ?? []),
            pr.server ?? "",
          ]),
        ]),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
  }, [live.gpus, query, statusFilter]);

  return (
    <div className="space-y-4">
      {live.gpus.length > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative w-full max-w-xs">
            <Search
              aria-hidden
              className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-faint"
            />
            <Input
              type="search"
              aria-label="Filter GPU hosts"
              placeholder="Filter host, GPU, process, model"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              className="pl-8"
            />
          </div>
          <Select
            aria-label="Filter GPU hosts by status"
            className="w-36"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
          >
            <option value="all">All statuses</option>
            <option value="ok">OK</option>
            <option value="error">Error</option>
            <option value="disabled">Disabled</option>
          </Select>
        </div>
      )}
      {live.gpus.length === 0 ? (
        <EmptyState title="No GPU hosts reporting yet">
          GPU hosts report utilisation and memory once an agent is running on the GPU machine.
        </EmptyState>
      ) : filtered.length === 0 ? (
        <EmptyState title="No GPU hosts match">Adjust the search or status filter.</EmptyState>
      ) : (
        filtered.map((h) => <GpuHostCard key={h.name} host={h} />)
      )}
      {showAdmin && isAdmin && <GpuHostAdmin serverNames={live.servers.map((s) => s.name)} />}
    </div>
  );
}

type GpuRowItem = GpuDevice & { _idx: number };
type GpuProcRow = { gpu: string; gpuIdx: number; pr: GpuProcess; key: string };

function GpuHostCard({ host }: { host: GpuHost }) {
  const gpuRows: GpuRowItem[] = host.gpus.map((g, _idx) => ({ ...g, _idx }));
  const procs: GpuProcRow[] = [];
  for (const g of host.gpus) {
    const gpu = g.index == null ? "?" : `GPU${g.index}`;
    const gpuIdx = g.index ?? Number.MAX_SAFE_INTEGER;
    for (const [idx, pr] of (g.processes ?? []).entries()) {
      procs.push({
        gpu,
        gpuIdx,
        pr,
        key: `${gpu}-${pr.pid ?? idx}-${pr.server ?? ""}-${pr.engine ?? ""}-${pr.used_mib ?? ""}-${idx}`,
      });
    }
  }

  const gpuCols: Column<GpuRowItem>[] = [
    {
      id: "gpu",
      header: "GPU",
      sortValue: (g) => g.index ?? Number.MAX_SAFE_INTEGER,
      cell: (g) => (
        <span className="readout whitespace-nowrap">{g.index == null ? "?" : `GPU${g.index}`}</span>
      ),
    },
    {
      id: "util",
      header: "Util",
      align: "right",
      sortValue: (g) => g.util_pct,
      cell: (g) => <span className="readout whitespace-nowrap">{fmtPctOr(g.util_pct)}</span>,
    },
    {
      id: "vram",
      header: "VRAM used / total",
      sortValue: (g) =>
        g.mem_used_mib != null && g.mem_total_mib ? (g.mem_used_mib / g.mem_total_mib) * 100 : null,
      cell: (g) => {
        const pct =
          g.mem_used_mib != null && g.mem_total_mib
            ? (g.mem_used_mib / g.mem_total_mib) * 100
            : null;
        return (
          <span className="whitespace-nowrap">
            <span className="readout">
              {fmtMiB(g.mem_used_mib)} / {fmtMiB(g.mem_total_mib)}
            </span>
            {pct != null && (
              <span className="ml-1.5 text-caption text-ink-muted">{Math.round(pct)}%</span>
            )}
          </span>
        );
      },
    },
    {
      id: "temp",
      header: "Temp",
      align: "right",
      sortValue: (g) => g.temp_c,
      cell: (g) => (
        <span className="readout whitespace-nowrap">
          {g.temp_c == null ? "—" : `${num(g.temp_c)} °C`}
        </span>
      ),
    },
    {
      id: "power",
      header: "Power",
      align: "right",
      sortValue: (g) => g.power_w,
      cell: (g) => (
        <span className="readout whitespace-nowrap">
          {g.power_w == null && g.power_limit_w == null
            ? "—"
            : `${num(g.power_w)} / ${num(g.power_limit_w)} W`}
        </span>
      ),
    },
  ];

  const procCols: Column<GpuProcRow>[] = [
    {
      id: "gpu",
      header: "GPU",
      sortValue: (r) => r.gpuIdx,
      cell: (r) => <span className="readout whitespace-nowrap">{r.gpu}</span>,
    },
    {
      id: "pid",
      header: "PID",
      sortValue: (r) => r.pr.pid,
      cell: (r) => <span className="readout whitespace-nowrap">{r.pr.pid ?? "—"}</span>,
    },
    {
      id: "process",
      header: "Process",
      sortValue: (r) => r.pr.name,
      cell: (r) => <span className="block max-w-28 truncate">{r.pr.name ?? "—"}</span>,
    },
    {
      id: "engine",
      header: "Engine",
      sortValue: (r) => r.pr.engine,
      cell: (r) => <span className="whitespace-nowrap">{r.pr.engine ?? "—"}</span>,
    },
    {
      id: "memory",
      header: "Memory",
      align: "right",
      sortValue: (r) => r.pr.used_mib,
      cell: (r) => <span className="readout whitespace-nowrap">{fmtMiB(r.pr.used_mib)}</span>,
    },
    {
      id: "model",
      header: "Model",
      sortValue: (r) => r.pr.model_hint ?? r.pr.engine_models?.join(", ") ?? null,
      cell: (r) => (
        <span className="readout block max-w-36 truncate">
          {r.pr.model_hint ?? r.pr.engine_models?.join(", ") ?? "—"}
        </span>
      ),
    },
    {
      id: "server",
      header: "Server",
      sortValue: (r) => r.pr.server,
      cell: (r) => <span className="whitespace-nowrap">{r.pr.server ?? "—"}</span>,
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title={host.name}
        description={`${host.source} · ${host.url}`}
        actions={<Freshness host={host} />}
      />
      <div className="space-y-3 p-4">
        {host.error && <p className="text-caption text-down break-all">Error: {host.error}</p>}
        <div className={cn("grid gap-4", procs.length > 0 && "md:grid-cols-2")}>
          <div className="min-w-0 rounded-control border border-hairline">
            <div className="flex items-center justify-between border-b border-hairline bg-inset/40 px-3 py-1.5">
              <span className="sign text-micro text-ink-muted">GPUs ({host.gpus.length})</span>
            </div>
            <DataTable<GpuRowItem>
              compact
              pageSize={0}
              caption={`GPUs on ${host.name}`}
              rows={gpuRows}
              columns={gpuCols}
              rowKey={(g) => String(g.index ?? `i${g._idx}`)}
            />
          </div>
          {procs.length > 0 && (
            <div className="min-w-0 rounded-control border border-hairline">
              <div className="flex items-center justify-between border-b border-hairline bg-inset/40 px-3 py-1.5">
                <span className="sign text-micro text-ink-muted">Processes ({procs.length})</span>
              </div>
              <DataTable<GpuProcRow>
                compact
                pageSize={0}
                caption={`GPU processes on ${host.name}`}
                rows={procs}
                columns={procCols}
                rowKey={(r) => r.key}
                searchText={(r) =>
                  `${r.gpu} ${r.pr.pid ?? ""} ${r.pr.name ?? ""} ${r.pr.engine ?? ""} ${r.pr.model_hint ?? ""} ${r.pr.engine_models?.join(" ") ?? ""} ${r.pr.server ?? ""}`
                }
                searchLabel="Filter processes"
              />
            </div>
          )}
        </div>
      </div>
    </Panel>
  );
}

export function InfrastructureTab({
  live,
  showAdmin = true,
}: {
  live: ObsPayload;
  showAdmin?: boolean;
}) {
  const isAdmin = atLeast(useUIContext(), "admin");
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "ok" | "error" | "disabled">("all");

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return live.nodes.filter((n) => {
      if (!hostMatchesStatus(n, statusFilter)) return false;
      if (!needle) return true;
      const haystack = [
        n.name,
        n.nodename ?? "",
        n.source,
        n.url,
        n.error ?? "",
        n.kernel ?? "",
        ...(n.containers ?? []).map((c) => c.name),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
  }, [live.nodes, query, statusFilter]);

  return (
    <div className="space-y-4">
      {live.nodes.length > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative w-full max-w-xs">
            <Search
              aria-hidden
              className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-faint"
            />
            <Input
              type="search"
              aria-label="Filter nodes"
              placeholder="Filter node, kernel, container"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              className="pl-8"
            />
          </div>
          <Select
            aria-label="Filter nodes by status"
            className="w-36"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as typeof statusFilter)}
          >
            <option value="all">All statuses</option>
            <option value="ok">OK</option>
            <option value="error">Error</option>
            <option value="disabled">Disabled</option>
          </Select>
        </div>
      )}
      {live.nodes.length === 0 ? (
        <EmptyState title="No nodes reporting yet">
          Node exporter and cAdvisor endpoints report CPU, memory and container usage for each
          machine.
        </EmptyState>
      ) : filtered.length === 0 ? (
        <EmptyState title="No nodes match">Adjust the search or status filter.</EmptyState>
      ) : (
        filtered.map((n) => <NodeCard key={n.name} node={n} />)
      )}
      {showAdmin && isAdmin && <NodeHostAdmin />}
    </div>
  );
}

function NodeCard({ node: n }: { node: NodeHost }) {
  const conts = n.containers ?? [];
  const containerCols: Column<NodeContainer>[] = [
    {
      id: "container",
      header: "Container",
      sortValue: (c) => c.name,
      cell: (c) => <span className="block truncate">{c.name}</span>,
    },
    {
      id: "memory",
      header: "Memory",
      align: "right",
      sortValue: (c) => c.mem_used_bytes,
      cell: (c) => <span className="readout">{fmtBytes(c.mem_used_bytes)}</span>,
    },
    {
      id: "cpu",
      header: "CPU seconds (cumulative)",
      align: "right",
      sortValue: (c) => c.cpu_seconds_total,
      cell: (c) => (
        <span className="readout">
          {c.cpu_seconds_total == null ? "—" : `${num(c.cpu_seconds_total)} s`}
        </span>
      ),
    },
  ];
  return (
    <Panel>
      <PanelHeader
        title={n.name}
        description={`${n.source} · ${n.url}${n.nodename ? ` · ${n.nodename}` : ""}`}
        actions={<Freshness host={n} />}
      />
      <div className="space-y-4 p-4">
        {n.error && <p className="text-caption text-down break-all">Error: {n.error}</p>}
        <dl className="grid grid-cols-2 gap-4 md:grid-cols-3 xl:grid-cols-6">
          <Stat
            label="CPU (approx.)"
            value={fmtPctOr(n.cpu_pct)}
            sub={n.cpu_count ? `${n.cpu_count} cores` : undefined}
          />
          <Stat
            label="Load 1 / 5 / 15"
            value={
              n.load1 == null
                ? "—"
                : [n.load1, n.load5, n.load15].map((v) => fmtFixed(v, 2)).join(" / ")
            }
          />
          <Stat
            label="Memory"
            value={fmtPctOr(n.mem_used_pct)}
            sub={`${fmtBytes(n.mem_used_bytes)} / ${fmtBytes(n.mem_total_bytes)}`}
          />
          <Stat
            label="Disk /"
            value={n.disk?.avail_bytes == null ? "—" : `${fmtBytes(n.disk.avail_bytes)} free`}
            sub={n.disk?.size_bytes ? `of ${fmtBytes(n.disk.size_bytes)}` : undefined}
          />
          <Stat
            label="Net rx / tx"
            value={`${fmtBytes(n.net_rx_bytes_total)} / ${fmtBytes(n.net_tx_bytes_total)}`}
            sub="since boot"
          />
          <Stat
            label="Uptime"
            value={fmtUptime(n.uptime_s)}
            sub={n.kernel ? `kernel ${n.kernel}` : undefined}
          />
        </dl>
        {conts.length > 0 && (
          <div>
            <div className="rounded-control border border-hairline">
              <DataTable<NodeContainer>
                compact
                pageSize={15}
                caption={`Containers on ${n.name}`}
                rows={conts}
                columns={containerCols}
                rowKey={(c) => c.id}
                searchText={(c) => c.name}
                searchLabel="Filter containers"
              />
            </div>
            {n.container_count != null && n.container_count > conts.length && (
              <p className="mt-2 text-caption text-ink-muted">
                Showing {conts.length} of {n.container_count} containers.
              </p>
            )}
          </div>
        )}
      </div>
    </Panel>
  );
}
