import { useQuery } from "@tanstack/react-query";
import { FileText, RotateCw, Search } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import {
  type Column,
  compareSortValues,
  DataTable,
  SortableTh,
  type SortState,
  toggleSort,
} from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import type {
  ObsCluster,
  ObsContainer,
  ObsEngine,
  ObsHostModel,
  ObsWorkload,
} from "@/features/dashboard/fleet";
import {
  type ConmanFleetLink,
  conmanLinksQuery,
  useConmanContainerAction,
} from "@/features/observe/fleet-control/api";
import { ContainerLogsDialog } from "@/features/observe/fleet-control/conman-panels";
import { atLeast, useUIContext } from "@/features/session/api";
import { fmtAge } from "@/lib/format";
import { dashOr, fmtFixed, fmtPctOr } from "./fmt";
import { K8sAdmin } from "./host-admin";
import { containerHealth, engineHealth, workloadHealth } from "./logic";
import type { ObsPayload } from "./types";

const num = (v: number | null | undefined) => (v == null ? "—" : v.toLocaleString());

const fmtMib = (v: number | null | undefined) => {
  if (v == null) return "—";
  return v >= 1024 ? `${(v / 1024).toFixed(1)} GiB` : `${Math.round(v)} MiB`;
};

const healthLabel = (h: string) => h.charAt(0).toUpperCase() + h.slice(1);

function engineSortValue(e: ObsEngine, col: string): string | number | null | undefined {
  switch (col) {
    case "server":
      return e.server;
    case "engine":
      return e.kind ?? e.server_type ?? null;
    case "status":
      return e.status ?? null;
    case "rw":
      return e.running == null && e.waiting == null ? null : (e.running ?? 0) + (e.waiting ?? 0);
    case "kv":
      return e.kv_cache_pct;
    case "tok":
      return e.gen_tok_s;
    case "k8s":
      return e.k8s ? `${e.k8s.cluster}/${e.k8s.namespace}/${e.k8s.name}` : null;
    default:
      return null;
  }
}

export function DeploymentsTab({
  live,
  showAdmin = true,
}: {
  live: ObsPayload;
  showAdmin?: boolean;
}) {
  const isAdmin = atLeast(useUIContext(), "admin");
  const d = live.deployments;
  const confirm = useConfirm();
  const linksQ = useQuery({ ...conmanLinksQuery, enabled: isAdmin });
  const containerAction = useConmanContainerAction();
  const [logTarget, setLogTarget] = useState<{
    agentId: string;
    containerId: string;
    label?: string;
  } | null>(null);

  const linkByContainer = useMemo(() => {
    const map = new Map<string, ConmanFleetLink>();
    for (const lnk of linksQ.data?.links ?? []) {
      if (lnk.container_name) {
        map.set(lnk.container_name.toLowerCase(), lnk);
      }
      if (lnk.gpu_host && lnk.container_name) {
        map.set(`${lnk.gpu_host.toLowerCase()}/${lnk.container_name.toLowerCase()}`, lnk);
      }
    }
    return map;
  }, [linksQ.data]);

  const [engineQuery, setEngineQuery] = useState("");
  const [engineKindFilter, setEngineKindFilter] = useState("");
  const [engineStatusFilter, setEngineStatusFilter] = useState("");
  const [engineSort, setEngineSort] = useState<SortState>(null);

  const [containerHostFilter, setContainerHostFilter] = useState("");
  const [containerEngineFilter, setContainerEngineFilter] = useState("");
  const [containerStateFilter, setContainerStateFilter] = useState("");

  const engines = d?.engines ?? [];
  const containers = d?.containers ?? [];

  const engineKinds = useMemo(
    () =>
      Array.from(
        new Set(engines.map((e) => e.kind ?? e.server_type).filter((x): x is string => Boolean(x))),
      ).sort(),
    [engines],
  );
  const engineStatuses = useMemo(
    () => Array.from(new Set(engines.map((e) => e.status ?? "unknown"))).sort(),
    [engines],
  );

  const filteredEngines = useMemo(() => {
    const needle = engineQuery.trim().toLowerCase();
    const out = engines.filter((e) => {
      const kind = e.kind ?? e.server_type ?? "";
      if (engineKindFilter && kind !== engineKindFilter) return false;
      const st = e.status ?? "unknown";
      if (engineStatusFilter && st !== engineStatusFilter) return false;
      if (needle) {
        const errs = [e.error, e.ray_metrics_error, e.ray_dashboard_error]
          .filter(Boolean)
          .join(" ");
        const k8sText = e.k8s
          ? `${e.k8s.cluster}/${e.k8s.namespace}/${e.k8s.name} ${e.k8s.status}`
          : "";
        const rayText = ((e.ray_apps ?? []) as { name?: string }[])
          .map((a) => a.name ?? "")
          .join(" ");
        if (
          !`${e.server} ${kind} ${st} ${errs} ${k8sText} ${rayText}`.toLowerCase().includes(needle)
        )
          return false;
      }
      return true;
    });
    if (engineSort) {
      out.sort((a, b) =>
        compareSortValues(
          engineSortValue(a, engineSort.id),
          engineSortValue(b, engineSort.id),
          engineSort.desc,
        ),
      );
    }
    return out;
  }, [engines, engineQuery, engineKindFilter, engineStatusFilter, engineSort]);

  const containerHosts = useMemo(
    () => Array.from(new Set(containers.map((c) => c.host))).sort(),
    [containers],
  );
  const containerEngines = useMemo(
    () =>
      Array.from(
        new Set(containers.map((c) => c.engine).filter((x): x is string => Boolean(x))),
      ).sort(),
    [containers],
  );
  const containerStates = useMemo(
    () => Array.from(new Set(containers.map((c) => c.state ?? "unknown"))).sort(),
    [containers],
  );

  const filteredContainers = useMemo(
    () =>
      containers.filter((c) => {
        if (containerHostFilter && c.host !== containerHostFilter) return false;
        if (containerEngineFilter && (c.engine ?? "") !== containerEngineFilter) return false;
        if (containerStateFilter && (c.state ?? "unknown") !== containerStateFilter) return false;
        return true;
      }),
    [containers, containerHostFilter, containerEngineFilter, containerStateFilter],
  );

  if (!d) {
    return (
      <EmptyState title="Deployments are not reported yet">Wait for the next scrape.</EmptyState>
    );
  }
  const workloads = d.clusters.flatMap((c) => c.workloads);
  const unhealthy =
    workloads.filter(
      (w) => workloadHealth(w.status) === "down" || workloadHealth(w.status) === "warn",
    ).length +
    d.containers.filter((c) => containerHealth(c) === "down").length +
    d.engines.filter((e) => engineHealth(e.status) === "down").length;

  const containerCols: Column<ObsContainer>[] = [
    {
      id: "host",
      header: "Host",
      sortValue: (c) => c.host,
      cell: (c) => c.host,
    },
    {
      id: "container",
      header: "Container",
      sortValue: (c) => c.name,
      cell: (c) => <span className="readout block truncate">{c.name}</span>,
    },
    {
      id: "engine",
      header: "Engine",
      sortValue: (c) => c.engine,
      cell: (c) => c.engine ?? "—",
    },
    {
      id: "model",
      header: "Model",
      sortValue: (c) => c.model,
      cell: (c) => <span className="readout block truncate">{dashOr(c.model)}</span>,
    },
    {
      id: "image",
      header: "Image",
      sortValue: (c) => (c.image ? `${c.image}${c.image_tag ? `:${c.image_tag}` : ""}` : null),
      cell: (c) => (
        <span className="readout block max-w-60 truncate text-caption">
          {c.image ? `${c.image}${c.image_tag ? `:${c.image_tag}` : ""}` : "—"}
        </span>
      ),
    },
    {
      id: "state",
      header: "State",
      sortValue: (c) =>
        c.oom_killed
          ? "oom_killed"
          : c.health
            ? `${c.state ?? "unknown"} · ${c.health}`
            : (c.state ?? "unknown"),
      cell: (c) => {
        const health = containerHealth(c);
        const label = c.health ? `${c.state ?? "unknown"} · ${c.health}` : (c.state ?? "unknown");
        return (
          <div className="flex flex-wrap items-center gap-1">
            <StatusBadge health={health} label={label} />
            {c.oom_killed && <StatusBadge health="down" label="OOM killed" />}
          </div>
        );
      },
    },
    {
      id: "restarts",
      header: "Restarts",
      align: "right",
      sortValue: (c) => c.restart_count,
      cell: (c) => <span className="readout">{num(c.restart_count)}</span>,
    },
    {
      id: "compose",
      header: "Compose",
      sortValue: (c) =>
        c.compose_project ? `${c.compose_project}/${c.compose_service ?? ""}` : null,
      cell: (c) => (
        <span className="text-caption">
          {c.compose_project ? `${c.compose_project}/${c.compose_service ?? ""}` : "—"}
        </span>
      ),
    },
    ...(linksQ.data?.configured
      ? ([
          {
            id: "conman",
            header: "Conman",
            cell: (c: ObsContainer) => {
              const lnk =
                linkByContainer.get(`${c.host.toLowerCase()}/${c.name.toLowerCase()}`) ??
                linkByContainer.get(c.name.toLowerCase());
              if (!lnk?.agent_id || !lnk?.container_id) {
                return <span className="text-caption text-ink-faint">—</span>;
              }
              const aid = lnk.agent_id;
              const cid = lnk.container_id;
              return (
                <div className="flex items-center gap-1">
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setLogTarget({ agentId: aid, containerId: cid, label: c.name })}
                  >
                    <FileText className="size-3.5" aria-hidden /> Logs
                  </Button>
                  {isAdmin && (
                    <Button
                      size="sm"
                      variant="ghost"
                      loading={containerAction.isPending}
                      onClick={() => {
                        void confirm({
                          title: `Restart ${c.name}?`,
                          body: `Restart container ${c.name} on Conman agent ${aid}.`,
                          confirmLabel: "Restart",
                        }).then((ok) => {
                          if (ok)
                            containerAction.mutate({
                              agentId: aid,
                              containerId: cid,
                              action: "restart",
                            });
                        });
                      }}
                    >
                      <RotateCw className="size-3.5" aria-hidden /> Restart
                    </Button>
                  )}
                </div>
              );
            },
          },
        ] satisfies Column<ObsContainer>[])
      : []),
  ];

  const onSortEngine = (id: string) => setEngineSort((prev) => toggleSort(prev, id));

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-4">
        <Stat label="Model servers" value={num(d.engines.length)} />
        <Stat label="Docker containers" value={num(d.containers.length)} />
        <Stat label="Kubernetes workloads" value={num(workloads.length)} />
        <Stat label="Unhealthy" value={num(unhealthy)} />
      </dl>

      <Panel>
        <PanelHeader
          title="Inference engines"
          description="Model servers the gateway scrapes directly."
        />
        {d.engines.length === 0 ? (
          <EmptyState title="No model servers configured">
            Add a model server on the Model servers page.
          </EmptyState>
        ) : (
          <div>
            <div className="flex flex-wrap items-center gap-2 border-b border-hairline px-4 py-3">
              <div className="relative w-full max-w-xs">
                <Search
                  aria-hidden
                  className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-faint"
                />
                <Input
                  type="search"
                  aria-label="Filter inference engines"
                  placeholder="Filter server, k8s, error"
                  value={engineQuery}
                  onChange={(e) => setEngineQuery(e.target.value)}
                  className="pl-8"
                />
              </div>
              <div className="ml-auto flex flex-wrap items-center gap-2">
                <Select
                  aria-label="Filter by engine"
                  className="w-36"
                  value={engineKindFilter}
                  onChange={(e) => setEngineKindFilter(e.target.value)}
                >
                  <option value="">All engines</option>
                  {engineKinds.map((k) => (
                    <option key={k} value={k}>
                      {k}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter by status"
                  className="w-36"
                  value={engineStatusFilter}
                  onChange={(e) => setEngineStatusFilter(e.target.value)}
                >
                  <option value="">All statuses</option>
                  {engineStatuses.map((s) => (
                    <option key={s} value={s}>
                      {healthLabel(s)}
                    </option>
                  ))}
                </Select>
              </div>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full min-w-[44rem] text-sm">
                <caption className="sr-only">Inference engines</caption>
                <thead>
                  <tr className="border-b border-hairline">
                    <SortableTh
                      id="server"
                      header="Server"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="engine"
                      header="Engine"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="status"
                      header="Status"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="rw"
                      header="Running / waiting"
                      align="right"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="kv"
                      header="KV cache"
                      align="right"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="tok"
                      header="Gen tok/s"
                      align="right"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                    <SortableTh
                      id="k8s"
                      header="Kubernetes"
                      sort={engineSort}
                      onSort={onSortEngine}
                    />
                  </tr>
                </thead>
                <tbody>
                  {filteredEngines.map((e) => (
                    <EngineRow key={e.server} e={e} />
                  ))}
                </tbody>
              </table>
              {filteredEngines.length === 0 && (
                <div className="px-4 py-10 text-center text-sm text-ink-muted">
                  No inference engines match the current filters.
                </div>
              )}
            </div>
          </div>
        )}
      </Panel>

      <Panel>
        <PanelHeader
          title="Models & replicas on GPU hosts"
          description="Replica counts and GPU VRAM used by Ray Serve deployments and other models on each host."
        />
        {(d.host_models ?? []).length === 0 ? (
          <EmptyState title="No GPU model processes attributed yet">
            Model replica counts and VRAM usage appear when GPU agents report running inference
            processes.
          </EmptyState>
        ) : (
          <DataTable<ObsHostModel>
            compact
            pageSize={25}
            caption="Models and replicas on GPU hosts"
            rows={d.host_models ?? []}
            rowKey={(r) => `${r.host}:${r.engine}:${r.model}:${r.server ?? ""}`}
            searchText={(r) =>
              `${r.model} ${r.engine} ${r.host} ${r.server ?? ""} ${r.gpus.join(" ")}`
            }
            searchLabel="Filter models or hosts"
            columns={[
              {
                id: "model",
                header: "Model / Deployment",
                sortValue: (r) => r.model,
                cell: (r) => <span className="readout font-semibold text-ink">{r.model}</span>,
              },
              {
                id: "engine",
                header: "Engine",
                sortValue: (r) => r.engine,
                cell: (r) => r.engine,
              },
              {
                id: "host",
                header: "Host / Server",
                sortValue: (r) => `${r.host} ${r.server ?? ""}`,
                cell: (r) => (
                  <span className="text-caption">
                    {r.host}
                    {r.server ? ` · ${r.server}` : ""}
                  </span>
                ),
              },
              {
                id: "replicas",
                header: "Replicas",
                align: "right",
                sortValue: (r) => r.replicas,
                cell: (r) => <span className="readout font-semibold">{num(r.replicas)}</span>,
              },
              {
                id: "vram",
                header: "VRAM used",
                align: "right",
                sortValue: (r) => r.vram_used_mib,
                cell: (r) => (
                  <span className="readout">
                    {fmtMib(r.vram_used_mib)}
                    {r.vram_used_mib != null && r.gpu_total_mib
                      ? ` (${Math.round((r.vram_used_mib / r.gpu_total_mib) * 100)}%)`
                      : ""}
                  </span>
                ),
              },
              {
                id: "gpus",
                header: "GPUs",
                sortValue: (r) => r.gpus.join(", "),
                cell: (r) => (
                  <span className="readout text-caption">
                    {r.gpus.length > 0 ? r.gpus.join(", ") : "—"}
                  </span>
                ),
              },
            ]}
          />
        )}
      </Panel>

      <Panel>
        <PanelHeader
          title="Docker containers"
          description="Inference containers the GPU agents found on their hosts."
        />
        {d.docker_errors.length > 0 && (
          <p className="border-b border-hairline px-4 py-2 text-caption text-warn">
            Docker discovery: {d.docker_errors.map((x) => `${x.host}: ${x.error}`).join(" · ")}
          </p>
        )}
        {d.containers.length === 0 ? (
          <EmptyState title="No inference containers found">
            Containers appear when a GPU agent with Docker access reports them.
          </EmptyState>
        ) : (
          <DataTable<ObsContainer>
            compact
            pageSize={25}
            caption="Docker containers"
            rows={filteredContainers}
            columns={containerCols}
            rowKey={(c) => `${c.host}/${c.name}`}
            searchText={(c) =>
              `${c.name} ${c.model ?? ""} ${c.image ?? ""} ${c.image_tag ?? ""} ${c.compose_project ?? ""} ${c.compose_service ?? ""} ${c.host} ${c.engine ?? ""}`
            }
            searchLabel="Filter containers"
            toolbar={
              <>
                <Select
                  aria-label="Filter containers by host"
                  className="w-36"
                  value={containerHostFilter}
                  onChange={(e) => setContainerHostFilter(e.target.value)}
                >
                  <option value="">All hosts</option>
                  {containerHosts.map((h) => (
                    <option key={h} value={h}>
                      {h}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter containers by engine"
                  className="w-36"
                  value={containerEngineFilter}
                  onChange={(e) => setContainerEngineFilter(e.target.value)}
                >
                  <option value="">All engines</option>
                  {containerEngines.map((eng) => (
                    <option key={eng} value={eng}>
                      {eng}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter containers by state"
                  className="w-36"
                  value={containerStateFilter}
                  onChange={(e) => setContainerStateFilter(e.target.value)}
                >
                  <option value="">All states</option>
                  {containerStates.map((st) => (
                    <option key={st} value={st}>
                      {st}
                    </option>
                  ))}
                </Select>
              </>
            }
            empty={
              <EmptyState title="No containers match">
                Adjust the search or filter selections.
              </EmptyState>
            }
          />
        )}
      </Panel>

      <Panel>
        <PanelHeader title="Kubernetes" description="Workloads on the registered clusters." />
        {d.clusters.length === 0 ? (
          <EmptyState title="No Kubernetes clusters registered">
            Register a cluster on the observability settings to see its inference workloads.
          </EmptyState>
        ) : (
          <div className="divide-y divide-hairline">
            {d.clusters.map((c) => (
              <ClusterBlock key={c.name} c={c} />
            ))}
          </div>
        )}
      </Panel>
      {showAdmin && isAdmin && <K8sAdmin />}
      <ContainerLogsDialog target={logTarget} onClose={() => setLogTarget(null)} />
    </div>
  );
}

function EngineRow({ e }: { e: ObsEngine }) {
  const errs = [
    e.error,
    e.ray_metrics_error && `metrics: ${e.ray_metrics_error}`,
    e.ray_dashboard_error && `dashboard: ${e.ray_dashboard_error}`,
  ].filter(Boolean);
  const apps = (e.ray_apps ?? []) as {
    name: string;
    status?: string;
    deployments?: {
      name: string;
      status?: string;
      replicas_healthy?: number | null;
      replicas_target?: number | null;
      replica_states?: Record<string, number>;
      replicas?: { id: string; state: string | null; node_ip: string | null; pid: number | null }[];
      gpu_replicas?: number | null;
      vram_used_mib?: number | null;
      gpus?: string[];
    }[];
  }[];
  return (
    <>
      <tr className="border-t border-hairline [&>td]:px-4 [&>td]:py-2.5">
        <td>
          <p className="font-semibold text-ink">{e.server}</p>
          {errs.length > 0 && (
            <p className="text-caption text-down break-all">{errs.join(" · ")}</p>
          )}
        </td>
        <td>{e.kind ?? e.server_type ?? "—"}</td>
        <td>
          <StatusBadge health={engineHealth(e.status)} label={healthLabel(e.status ?? "unknown")} />
        </td>
        <td className="readout text-right">
          {e.running == null && e.waiting == null ? "—" : `${num(e.running)} / ${num(e.waiting)}`}
        </td>
        <td className="readout text-right">{fmtPctOr(e.kv_cache_pct)}</td>
        <td className="readout text-right">{fmtFixed(e.gen_tok_s, 1)}</td>
        <td className="text-caption">
          {e.k8s ? `${e.k8s.cluster}/${e.k8s.namespace}/${e.k8s.name} (${e.k8s.status})` : "—"}
        </td>
      </tr>
      {apps.map((app) => (
        <tr
          key={`${e.server}-${app.name}`}
          className="[&>td]:px-4 [&>td]:py-1.5 text-caption text-ink-muted"
        >
          <td className="pl-8" colSpan={2}>
            Ray app {app.name}
          </td>
          <td>{app.status ?? "—"}</td>
          <td colSpan={4}>
            {(app.deployments ?? [])
              .map((dep) => {
                const reps = dep.replicas_healthy ?? dep.gpu_replicas;
                const repTxt =
                  reps != null
                    ? dep.replicas_target != null
                      ? ` · ${reps}/${dep.replicas_target} replicas`
                      : ` · ${reps} ${reps === 1 ? "replica" : "replicas"}`
                    : "";
                const states = Object.entries(dep.replica_states ?? {})
                  .filter(([k]) => k !== "RUNNING")
                  .map(([k, v]) => `${v} ${k.toLowerCase()}`);
                const stateTxt = states.length ? ` (${states.join(", ")})` : "";
                const nodes = [
                  ...new Set((dep.replicas ?? []).map((r) => r.node_ip).filter(Boolean)),
                ];
                const nodeTxt = nodes.length ? ` on ${nodes.join(", ")}` : "";
                const vramTxt =
                  dep.vram_used_mib != null
                    ? ` · ${fmtMib(dep.vram_used_mib)}${dep.gpus?.length ? ` on ${dep.gpus.join(", ")}` : ""}`
                    : "";
                return `${dep.name}: ${dep.status ?? "unknown"}${repTxt}${stateTxt}${nodeTxt}${vramTxt}`;
              })
              .join(" · ") || "No deployments"}
          </td>
        </tr>
      ))}
    </>
  );
}

function ClusterBlock({ c }: { c: ObsCluster }) {
  const [nsFilter, setNsFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");

  const namespaces = useMemo(
    () =>
      Array.from(
        new Set(c.workloads.map((w) => w.namespace).filter((x): x is string => Boolean(x))),
      ).sort(),
    [c.workloads],
  );
  const statuses = useMemo(
    () => Array.from(new Set(c.workloads.map((w) => w.status))).sort(),
    [c.workloads],
  );

  const filteredWorkloads = useMemo(
    () =>
      c.workloads.filter((w) => {
        if (nsFilter && (w.namespace ?? "") !== nsFilter) return false;
        if (statusFilter && w.status !== statusFilter) return false;
        return true;
      }),
    [c.workloads, nsFilter, statusFilter],
  );

  const workloadCols: Column<ObsWorkload>[] = [
    {
      id: "workload",
      header: "Workload",
      sortValue: (w) => w.name,
      cell: (w) => (
        <>
          <p className="readout font-semibold text-ink">{w.name}</p>
          {w.namespace && <p className="text-caption text-ink-muted">{w.namespace}</p>}
        </>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (w) => w.status,
      cell: (w) => <StatusBadge health={workloadHealth(w.status)} label={healthLabel(w.status)} />,
    },
    {
      id: "ready",
      header: "Ready / desired",
      align: "right",
      sortValue: (w) => w.replicas_ready ?? w.replicas_desired,
      cell: (w) => (
        <span className="readout">
          {num(w.replicas_ready)} / {num(w.replicas_desired)}
        </span>
      ),
    },
    {
      id: "restarts",
      header: "Restarts",
      align: "right",
      sortValue: (w) => w.restarts,
      cell: (w) => <span className="readout">{num(w.restarts)}</span>,
    },
    {
      id: "image",
      header: "Image",
      sortValue: (w) => (w.image ? `${w.image}${w.image_tag ? `:${w.image_tag}` : ""}` : null),
      cell: (w) => (
        <span className="readout block max-w-52 truncate text-caption">
          {w.image ? `${w.image}${w.image_tag ? `:${w.image_tag}` : ""}` : "—"}
        </span>
      ),
    },
    {
      id: "nodes",
      header: "Nodes",
      sortValue: (w) => (w.nodes.length ? w.nodes.join(", ") : null),
      cell: (w) => <span className="text-caption">{w.nodes.join(", ") || "—"}</span>,
    },
    {
      id: "problems",
      header: "Problems",
      sortValue: (w) => ((w.problems ?? []).length ? (w.problems ?? []).join("; ") : null),
      cell: (w) => (
        <span className="text-caption text-warn">{(w.problems ?? []).join("; ") || "—"}</span>
      ),
    },
  ];

  return (
    <div className="space-y-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="font-semibold text-ink">{c.name}</p>
          <p className="truncate text-caption text-ink-muted">
            {c.api_url ?? "in-cluster"} ·{" "}
            {c.namespaces.length ? c.namespaces.join(", ") : "all namespaces"}
            {c.fetched_at ? ` · ${fmtAge(c.fetched_at)}` : ""}
          </p>
        </div>
        <StatusBadge
          health={
            c.status === "ok"
              ? "ok"
              : c.status === "disabled"
                ? "idle"
                : c.status === "degraded"
                  ? "warn"
                  : c.status === "unsupported"
                    ? "idle"
                    : c.status === "unreachable"
                      ? "down"
                      : "unknown"
          }
          label={c.status}
        />
      </div>
      {c.error && <p className="text-caption text-down break-all">{c.error}</p>}
      {c.workloads.length === 0 ? (
        <p className="text-caption text-ink-muted">No inference workloads found in this cluster.</p>
      ) : (
        <div className="rounded-control border border-hairline">
          <DataTable<ObsWorkload>
            compact
            pageSize={25}
            caption={`Workloads in ${c.name}`}
            rows={filteredWorkloads}
            columns={workloadCols}
            rowKey={(w) => `${w.namespace ?? ""}/${w.name}`}
            searchText={(w) =>
              `${w.name} ${w.namespace ?? ""} ${w.image ?? ""} ${w.image_tag ?? ""} ${w.nodes.join(" ")} ${(w.problems ?? []).join(" ")}`
            }
            searchLabel="Filter workloads"
            toolbar={
              <>
                <Select
                  aria-label="Filter workloads by namespace"
                  className="w-40"
                  value={nsFilter}
                  onChange={(e) => setNsFilter(e.target.value)}
                >
                  <option value="">All namespaces</option>
                  {namespaces.map((ns) => (
                    <option key={ns} value={ns}>
                      {ns}
                    </option>
                  ))}
                </Select>
                <Select
                  aria-label="Filter workloads by status"
                  className="w-36"
                  value={statusFilter}
                  onChange={(e) => setStatusFilter(e.target.value)}
                >
                  <option value="">All statuses</option>
                  {statuses.map((st) => (
                    <option key={st} value={st}>
                      {healthLabel(st)}
                    </option>
                  ))}
                </Select>
              </>
            }
            empty={
              <EmptyState title="No workloads match">
                Adjust the search or filter selections.
              </EmptyState>
            }
          />
        </div>
      )}
    </div>
  );
}
