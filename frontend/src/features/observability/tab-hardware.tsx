import { type ReactNode, useState } from "react";
import { type Column, DataTable } from "@/components/ui/data-table";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { atLeast, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { fmtAge, parseUtc } from "@/lib/format";
import { fmtBytes, fmtFixed, fmtMiB, fmtPctOr, fmtUptime } from "./fmt";
import { GpuHostAdmin, NodeHostAdmin } from "./host-admin";
import type { GpuDevice, GpuHost, GpuProcess, NodeHost, ObsGroup, ObsPayload } from "./types";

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

export function GroupsTab({ live }: { live: ObsPayload }) {
  const [view, setView] = useState<"cards" | "list">(() =>
    localStorage.getItem(VIEW_KEY) === "list" ? "list" : "cards",
  );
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
  if (!live.groups.length) {
    return (
      <EmptyState title="No model groups yet">
        Groups appear once models are scraped from a model server.
      </EmptyState>
    );
  }
  if (view === "cards") {
    return (
      <div className="space-y-3">
        <div className="flex justify-end">{toggle}</div>
        <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {live.groups.map((g) => (
            <Panel key={g.group}>
              <PanelHeader
                title={g.group}
                description={`${g.totals.instance_count} ${g.totals.instance_count === 1 ? "instance" : "instances"} · ${g.totals.gpu_count} GPUs`}
              />
              <dl className="grid grid-cols-2 gap-3 p-4">
                <Stat label="RPS" value={fmtFixed(g.totals.rps_60s, 2)} />
                <Stat label="Tok/s" value={fmtFixed(g.totals.tok_s, 1)} />
                <Stat label="Queue" value={num(g.totals.server_waiting ?? g.totals.waiting)} />
                <Stat label="GPU util" value={fmtPctOr(g.totals.gpu_util_avg_pct)} />
                <Stat
                  label="VRAM"
                  value={
                    g.totals.vram_total_mib == null
                      ? "—"
                      : `${fmtMiB(g.totals.vram_used_mib)} / ${fmtMiB(g.totals.vram_total_mib)}`
                  }
                />
              </dl>
              <ul className="divide-y divide-hairline border-t border-hairline">
                {g.instances.map((i) => (
                  <li
                    key={`${i.server}/${i.model}`}
                    className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-sm"
                  >
                    <span className="readout truncate">
                      {i.model} <span className="text-ink-muted">@ {i.server}</span>
                    </span>
                    <span className="text-caption text-ink-muted">{i.gpu_note}</span>
                  </li>
                ))}
              </ul>
            </Panel>
          ))}
        </div>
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
        rows={live.groups}
        columns={cols}
        rowKey={(g) => g.group}
        searchText={(g) => `${g.group} ${g.instances.map((i) => i.model).join(" ")}`}
        searchLabel="Filter groups"
        empty={
          <EmptyState title="No model groups yet">
            Groups appear once models are scraped from a model server.
          </EmptyState>
        }
      />
    </div>
  );
}

export function GpusTab({ live }: { live: ObsPayload }) {
  const isAdmin = atLeast(useUIContext(), "admin");
  return (
    <div className="space-y-4">
      {live.gpus.length === 0 ? (
        <EmptyState title="No GPU hosts reporting yet">
          GPU hosts report utilisation and memory once an agent is running on the GPU machine.
        </EmptyState>
      ) : (
        live.gpus.map((h) => <GpuHostCard key={h.name} host={h} />)
      )}
      {isAdmin && <GpuHostAdmin serverNames={live.servers.map((s) => s.name)} />}
    </div>
  );
}

function GpuHostCard({ host }: { host: GpuHost }) {
  const procs: { gpu: string; pr: GpuProcess }[] = [];
  for (const g of host.gpus) {
    for (const pr of g.processes ?? [])
      procs.push({ gpu: g.index == null ? "?" : `GPU${g.index}`, pr });
  }
  return (
    <Panel>
      <PanelHeader
        title={host.name}
        description={`${host.source} · ${host.url}`}
        actions={<Freshness host={host} />}
      />
      <div className="space-y-4 p-4">
        {host.error && <p className="text-caption text-down break-all">Error: {host.error}</p>}
        <div className="overflow-x-auto">
          <table className="w-full min-w-[32rem] text-sm">
            <caption className="sr-only">GPUs on {host.name}</caption>
            <thead>
              <tr className="sign text-left text-ink-muted [&>th]:px-2 [&>th]:py-2">
                <th scope="col">GPU</th>
                <th scope="col" className="text-right">
                  Util
                </th>
                <th scope="col">VRAM used / total</th>
                <th scope="col" className="text-right">
                  Temp
                </th>
                <th scope="col" className="text-right">
                  Power
                </th>
              </tr>
            </thead>
            <tbody>
              {host.gpus.map((g, i) => (
                <GpuRow key={g.index ?? `i${i}`} g={g} />
              ))}
            </tbody>
          </table>
        </div>
        {procs.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[36rem] text-sm">
              <caption className="sr-only">GPU processes on {host.name}</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-2 [&>th]:py-2">
                  <th scope="col">GPU</th>
                  <th scope="col">PID</th>
                  <th scope="col">Process</th>
                  <th scope="col">Engine</th>
                  <th scope="col" className="text-right">
                    Memory
                  </th>
                  <th scope="col">Model</th>
                  <th scope="col">Server</th>
                </tr>
              </thead>
              <tbody>
                {procs.map(({ gpu, pr }) => (
                  <tr
                    key={`${gpu}-${pr.pid}-${pr.server ?? ""}-${pr.engine ?? ""}-${pr.used_mib ?? ""}`}
                    className="border-t border-hairline [&>td]:px-2 [&>td]:py-2"
                  >
                    <td className="readout">{gpu}</td>
                    <td className="readout">{pr.pid ?? "—"}</td>
                    <td className="truncate">{pr.name ?? "—"}</td>
                    <td>{pr.engine ?? "—"}</td>
                    <td className="readout text-right">{fmtMiB(pr.used_mib)}</td>
                    <td className="readout truncate">
                      {pr.model_hint ?? pr.engine_models?.join(", ") ?? "—"}
                    </td>
                    <td className="truncate">{pr.server ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </Panel>
  );
}

function GpuRow({ g }: { g: GpuDevice }) {
  const pct =
    g.mem_used_mib != null && g.mem_total_mib ? (g.mem_used_mib / g.mem_total_mib) * 100 : null;
  return (
    <tr className="border-t border-hairline [&>td]:px-2 [&>td]:py-2">
      <td className="readout">{g.index == null ? "?" : `GPU${g.index}`}</td>
      <td className="readout text-right">{fmtPctOr(g.util_pct)}</td>
      <td>
        <span className="readout">
          {fmtMiB(g.mem_used_mib)} / {fmtMiB(g.mem_total_mib)}
        </span>
        {pct != null && (
          <span className="ml-2 text-caption text-ink-muted">{Math.round(pct)}%</span>
        )}
      </td>
      <td className="readout text-right">{g.temp_c == null ? "—" : `${num(g.temp_c)} °C`}</td>
      <td className="readout text-right">
        {g.power_w == null && g.power_limit_w == null
          ? "—"
          : `${num(g.power_w)} / ${num(g.power_limit_w)} W`}
      </td>
    </tr>
  );
}

export function InfrastructureTab({ live }: { live: ObsPayload }) {
  const isAdmin = atLeast(useUIContext(), "admin");
  return (
    <div className="space-y-4">
      {live.nodes.length === 0 ? (
        <EmptyState title="No nodes reporting yet">
          Node exporter and cAdvisor endpoints report CPU, memory and container usage for each
          machine.
        </EmptyState>
      ) : (
        live.nodes.map((n) => <NodeCard key={n.name} node={n} />)
      )}
      {isAdmin && <NodeHostAdmin />}
    </div>
  );
}

function NodeCard({ node: n }: { node: NodeHost }) {
  const conts = n.containers ?? [];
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
          <div className="overflow-x-auto">
            <table className="w-full min-w-[28rem] text-sm">
              <caption className="sr-only">Containers on {n.name}</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-2 [&>th]:py-2">
                  <th scope="col">Container</th>
                  <th scope="col" className="text-right">
                    Memory
                  </th>
                  <th scope="col" className="text-right">
                    CPU seconds (cumulative)
                  </th>
                </tr>
              </thead>
              <tbody>
                {conts.map((c) => (
                  <tr key={c.id} className="border-t border-hairline [&>td]:px-2 [&>td]:py-2">
                    <td className="truncate">{c.name}</td>
                    <td className="readout text-right">{fmtBytes(c.mem_used_bytes)}</td>
                    <td className="readout text-right">
                      {c.cpu_seconds_total == null ? "—" : `${num(c.cpu_seconds_total)} s`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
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
