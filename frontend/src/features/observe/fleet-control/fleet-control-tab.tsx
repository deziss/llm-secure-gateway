import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  AlertTriangle,
  Box,
  CheckCircle2,
  Cpu,
  FileText,
  Info,
  Play,
  RefreshCw,
  RotateCw,
  Server,
  Settings,
  ShieldAlert,
  Square,
  Terminal,
} from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { atLeast, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { ApiError } from "@/lib/errors";
import { fmtAge, fmtMs, fmtNumber, fmtPct } from "@/lib/format";
import {
  type ConmanAgent,
  type ConmanContainer,
  type ConmanFleetResponse,
  type ConmanReplicaGroup,
  type ConmanScope,
  type ContainerAction,
  conmanAgentContainersQuery,
  conmanFleetQuery,
  conmanKubectlHintsQuery,
  type FleetCapacityStatus,
  type FleetGpuDevice,
  type FleetGpuHost,
  type FleetModelRow,
  type FleetRecommendation,
  fleetControlQuery,
  useConmanContainerAction,
  useConmanSwarmScale,
} from "./api";
import {
  ConmanConfigDialog,
  ConmanStacksSection,
  ContainerInspectDialog,
  ContainerLogsDialog,
  ScopeDetailModal,
} from "./conman-panels";

function capacityHealth(status: FleetCapacityStatus): Health {
  switch (status) {
    case "optimal":
      return "ok";
    case "constrained":
      return "warn";
    case "saturated":
    case "degraded":
      return "down";
  }
}

function recHealth(severity: FleetRecommendation["severity"]): Health {
  if (severity === "critical") return "down";
  if (severity === "warn") return "warn";
  return "idle";
}

function fmtVramMb(mb: number | null | undefined): string {
  if (mb == null || !Number.isFinite(mb)) return "—";
  if (mb <= 0) return "0 MiB";
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GiB` : `${Math.round(mb)} MiB`;
}

function hasOpenCircuit(row: FleetModelRow): boolean {
  return row.servers.some((s) => s.circuit_state === "open" || s.circuit_state === "half_open");
}

function conmanItemHealth(rawStatus?: string): Health {
  const s = (rawStatus ?? "").toLowerCase();
  if (!s) return "unknown";
  if (["ok", "online", "healthy", "running", "ready", "active"].some((w) => s.includes(w)))
    return "ok";
  if (["warn", "degraded", "starting", "restarting", "pending"].some((w) => s.includes(w)))
    return "warn";
  if (["down", "offline", "error", "unhealthy", "failed", "dead"].some((w) => s.includes(w)))
    return "down";
  if (["stopped", "exited", "idle", "paused"].some((w) => s.includes(w))) return "idle";
  return "unknown";
}

export function FleetControlTab() {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const fleet = useQuery(fleetControlQuery);
  const conman = useQuery(conmanFleetQuery);

  const data = fleet.data;
  const summary = data?.summary;

  const modelColumns: Column<FleetModelRow>[] = [
    {
      id: "model",
      header: "Model",
      sortValue: (m) => m.model,
      cell: (m) => {
        const openCircuit = m.servers.some((s) => s.circuit_state === "open");
        const halfOpen = !openCircuit && m.servers.some((s) => s.circuit_state === "half_open");
        return (
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="readout font-semibold text-ink">{m.model}</span>
              {m.quarantined && (
                <Badge tone="down" className="gap-1">
                  <ShieldAlert className="size-3" aria-hidden /> Quarantined
                </Badge>
              )}
              {openCircuit && <Badge tone="down">Circuit open</Badge>}
              {halfOpen && <Badge tone="warn">Circuit half-open</Badge>}
            </div>
            {m.quarantine_reason && (
              <p className="mt-0.5 truncate text-caption text-down">{m.quarantine_reason}</p>
            )}
          </div>
        );
      },
    },
    {
      id: "servers",
      header: "Servers",
      sortValue: (m) => m.servers.map((s) => s.name).join(","),
      cell: (m) =>
        m.servers.length === 0 ? (
          <span className="text-caption text-ink-faint">—</span>
        ) : (
          <div className="flex flex-wrap gap-1">
            {m.servers.map((s) => (
              <Badge
                key={s.name}
                tone={
                  s.quarantined || s.circuit_state === "open"
                    ? "down"
                    : s.status === "ok"
                      ? "neutral"
                      : "warn"
                }
              >
                {s.name}
                {s.circuit_state !== "closed" ? ` (${s.circuit_state})` : ""}
              </Badge>
            ))}
          </div>
        ),
    },
    {
      id: "replicas",
      header: "Replicas",
      align: "right",
      sortValue: (m) => m.healthy_replicas,
      cell: (m) => (
        <div className="readout whitespace-nowrap">
          <span className={cn(m.degraded_replicas > 0 && "font-semibold text-warn")}>
            {m.healthy_replicas}/{m.replicas}
          </span>
          {m.k8s_desired_replicas != null && (
            <p className="text-micro text-ink-faint">
              k8s {m.k8s_ready_replicas ?? 0}/{m.k8s_desired_replicas}
            </p>
          )}
        </div>
      ),
    },
    {
      id: "kv",
      header: "KV cache",
      align: "right",
      sortValue: (m) => m.kv_cache_pct,
      cell: (m) => (
        <span
          className={cn(
            "readout",
            m.kv_cache_pct != null && m.kv_cache_pct >= 88
              ? "font-semibold text-down"
              : m.kv_cache_pct != null && m.kv_cache_pct >= 70
                ? "font-semibold text-warn"
                : "text-ink",
          )}
        >
          {fmtPct(m.kv_cache_pct)}
        </span>
      ),
    },
    {
      id: "queue",
      header: "Queue",
      align: "right",
      sortValue: (m) => m.queue_depth,
      cell: (m) => (
        <div className="readout whitespace-nowrap">
          <span className={cn(m.waiting >= 4 && "font-semibold text-warn")}>
            {fmtNumber(m.queue_depth)}
          </span>
          <p className="text-micro text-ink-faint">
            {m.running}r / {m.waiting}w
          </p>
        </div>
      ),
    },
    {
      id: "ttft",
      header: "TTFT p50",
      align: "right",
      className: "hidden lg:table-cell",
      sortValue: (m) => m.ttft_p50_ms,
      cell: (m) => (
        <div className="readout whitespace-nowrap">
          <span>{fmtMs(m.ttft_p50_ms)}</span>
          {m.ttft_p95_ms != null && (
            <p className="text-micro text-ink-faint">p95 {fmtMs(m.ttft_p95_ms)}</p>
          )}
        </div>
      ),
    },
    {
      id: "tok_s",
      header: "Tok/s",
      align: "right",
      sortValue: (m) => m.tok_s,
      cell: (m) => <span className="readout">{fmtNumber(m.tok_s)}</span>,
    },
    {
      id: "vram",
      header: "VRAM",
      align: "right",
      className: "hidden md:table-cell",
      sortValue: (m) => m.vram_allocated_mb,
      cell: (m) => <span className="readout">{fmtVramMb(m.vram_allocated_mb)}</span>,
    },
    {
      id: "agents",
      header: "Max agents",
      align: "right",
      sortValue: (m) => m.estimated_max_concurrent_agents,
      cell: (m) => (
        <span className="readout">
          {m.estimated_max_concurrent_agents == null
            ? "—"
            : fmtNumber(m.estimated_max_concurrent_agents)}
        </span>
      ),
    },
    {
      id: "headroom",
      header: "Headroom",
      align: "right",
      className: "hidden sm:table-cell",
      sortValue: (m) => m.headroom_pct,
      cell: (m) => <span className="readout">{fmtPct(m.headroom_pct)}</span>,
    },
    {
      id: "status",
      header: "Capacity",
      sortValue: (m) => m.capacity_status,
      cell: (m) => (
        <StatusBadge health={capacityHealth(m.capacity_status)} label={m.capacity_status} />
      ),
    },
  ];

  if (fleet.isPending && !data) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-24" />
        <Skeleton className="h-40" />
        <Skeleton className="h-64" />
      </div>
    );
  }

  if (fleet.isError && !data) {
    return (
      <Panel>
        <div role="alert" className="flex flex-wrap items-center gap-3 p-6 text-sm">
          <AlertTriangle className="size-4 text-down" aria-hidden />
          <span className="text-ink">
            Failed to load Fleet Control snapshot (
            {fleet.error instanceof ApiError ? fleet.error.message : "network error"}).
          </span>
          <Button size="sm" onClick={() => fleet.refetch()}>
            Retry
          </Button>
        </div>
      </Panel>
    );
  }

  const recs = data?.recommendations ?? [];
  const criticalCount = recs.filter((r) => r.severity === "critical").length;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 text-caption text-ink-muted">
        <span className="readout">
          Snapshot {data?.generated_at ? `updated ${fmtAge(data.generated_at)}` : "—"}
        </span>
        <Button
          size="sm"
          onClick={() => {
            void fleet.refetch();
            void conman.refetch();
          }}
          loading={fleet.isFetching && !fleet.isPending}
        >
          <RefreshCw aria-hidden /> Refresh
        </Button>
      </div>

      {/* KPI summary band */}
      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-3 lg:grid-cols-6">
        <Stat
          label="GPUs total"
          value={summary ? fmtNumber(summary.gpus_total) : "—"}
          sub={summary ? `${fmtNumber(summary.hosts)} host(s)` : undefined}
        />
        <Stat
          label="VRAM used / free"
          value={summary ? `${fmtNumber(summary.vram_used_gib)} GiB` : "—"}
          sub={
            summary
              ? `${fmtNumber(summary.vram_free_gib)} free · ${fmtNumber(summary.vram_total_gib)} total`
              : undefined
          }
        />
        <Stat
          label="Healthy servers"
          value={
            summary
              ? `${fmtNumber(summary.servers_healthy)} / ${fmtNumber(summary.servers_total)}`
              : "—"
          }
          sub={
            summary && summary.servers_total > summary.servers_healthy
              ? `${summary.servers_total - summary.servers_healthy} degraded`
              : "All healthy"
          }
        />
        <Stat
          label="Saturated models"
          value={summary ? fmtNumber(summary.models_saturated) : "—"}
          sub={summary ? `of ${fmtNumber(summary.models_total)} models` : undefined}
        />
        <Stat
          label="Quarantines / circuits"
          value={
            summary
              ? `${fmtNumber(summary.active_quarantines)} / ${fmtNumber(summary.open_circuits)}`
              : "—"
          }
          sub="Active quarantines · open circuits"
        />
        <Stat
          label="Total tok/s"
          value={summary ? fmtNumber(summary.total_tok_s) : "—"}
          sub={
            summary
              ? `${fmtNumber(summary.total_running)} running · ${fmtNumber(summary.total_waiting)} waiting`
              : undefined
          }
        />
      </dl>

      {/* Actionable Recommendations */}
      <Panel>
        <PanelHeader
          icon={<AlertTriangle aria-hidden />}
          title="Actionable recommendations"
          description="Deterministic capacity, KV-cache, circuit-breaker, quarantine and GPU health advisories."
          actions={
            recs.length > 0 ? (
              <div className="flex items-center gap-1.5">
                {criticalCount > 0 && <Badge tone="down">{criticalCount} critical</Badge>}
                <Badge tone="neutral">{recs.length} total</Badge>
              </div>
            ) : (
              <Badge tone="ok">Nominal</Badge>
            )
          }
        />
        {recs.length === 0 ? (
          <div className="flex items-center gap-2.5 px-4 py-4 text-sm text-ink-muted">
            <CheckCircle2 className="size-4 shrink-0 text-ok" aria-hidden />
            <span>
              All monitored models, servers and GPUs are operating within nominal thresholds.
            </span>
          </div>
        ) : (
          <ul className="divide-y divide-hairline">
            {recs.map((rec) => (
              <li
                key={`${rec.code}-${rec.target}-${rec.severity}-${rec.message}`}
                className="flex flex-col gap-1.5 px-4 py-3 sm:flex-row sm:items-start sm:justify-between sm:gap-4"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <StatusBadge health={recHealth(rec.severity)} label={rec.severity} />
                    <Badge tone="neutral" className="readout">
                      {rec.target}
                    </Badge>
                    <span className="readout text-micro text-ink-faint">{rec.code}</span>
                  </div>
                  <p className="text-sm font-medium text-ink">{rec.message}</p>
                  <p className="text-caption text-ink-muted">Recommended: {rec.action}</p>
                </div>
              </li>
            ))}
          </ul>
        )}
      </Panel>

      {/* Model Deployment & Capacity Matrix */}
      <Panel>
        <PanelHeader
          icon={<Activity aria-hidden />}
          title="Model deployment & capacity matrix"
          description="Per-model replica health, KV cache saturation, queue depth, throughput, VRAM allocation and estimated concurrent agent capacity."
        />
        <DataTable
          caption="Model deployment and capacity matrix"
          rows={data?.models ?? []}
          rowKey={(m) => m.model}
          columns={modelColumns}
          searchText={(m) =>
            `${m.model} ${m.capacity_status} ${m.servers.map((s) => `${s.name} ${s.circuit_state}`).join(" ")} ${hasOpenCircuit(m) ? "circuit" : ""}`
          }
          searchLabel="Filter models or servers"
          empty={
            <EmptyState title="No deployed models found">
              Configure inference backends or start model telemetry polling to populate the matrix.
            </EmptyState>
          }
        />
      </Panel>

      {/* GPU Inventory strip */}
      <Panel>
        <PanelHeader
          icon={<Cpu aria-hidden />}
          title="GPU inventory"
          description="Per-host GPU compute utilisation, VRAM allocation, thermal, power and XID error counters."
        />
        {(data?.gpu_hosts ?? []).length === 0 ? (
          <EmptyState title="No GPU hosts reported">
            Connect GPU telemetry agents to inspect per-device utilisation, VRAM and thermal health.
          </EmptyState>
        ) : (
          <div className="grid gap-4 p-4 lg:grid-cols-2">
            {(data?.gpu_hosts ?? []).map((host) => (
              <GpuHostCard key={host.name} host={host} />
            ))}
          </div>
        )}
      </Panel>

      {/* Optional Conman Containers & Kubernetes Scopes */}
      <ConmanSection
        isAdmin={isAdmin}
        data={conman.data}
        isPending={conman.isPending}
        isError={conman.isError}
        error={conman.error}
        onRetry={() => void conman.refetch()}
      />
    </div>
  );
}

function GpuHostCard({ host }: { host: FleetGpuHost }) {
  const hostHealth: Health =
    host.status === "ok" ? "ok" : host.status === "plan_limit" ? "warn" : "down";
  return (
    <div className="rounded-panel border border-hairline bg-inset/40 p-3.5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <Server className="size-4 shrink-0 text-accent-fg" aria-hidden />
          <span className="truncate font-semibold text-ink">{host.name}</span>
          {host.source && <Badge tone="neutral">{host.source}</Badge>}
        </div>
        <div className="flex items-center gap-2">
          <span className="readout text-caption text-ink-muted">
            {fmtNumber(host.vram_used_gib)} / {fmtNumber(host.vram_total_gib)} GiB
            {host.avg_util_pct != null ? ` · ${fmtPct(host.avg_util_pct)} util` : ""}
          </span>
          <StatusBadge health={hostHealth} label={host.status} />
        </div>
      </div>

      {host.error && (
        <p className="rounded-control bg-down-soft px-2.5 py-1.5 text-caption text-down">
          {host.error}
        </p>
      )}

      {host.gpus.length === 0 ? (
        <p className="text-caption text-ink-faint">No GPUs enumerated on this host.</p>
      ) : (
        <div className="grid gap-2 sm:grid-cols-2">
          {host.gpus.map((g, idx) => (
            <GpuDeviceChip key={`${host.name}-gpu-${g.index ?? idx}`} gpu={g} />
          ))}
        </div>
      )}
    </div>
  );
}

function GpuDeviceChip({ gpu }: { gpu: FleetGpuDevice }) {
  const xid = gpu.xid_errors ?? 0;
  const highTemp = gpu.temp_c != null && gpu.temp_c >= 83;
  return (
    <div className="rounded-control border border-hairline bg-raised p-2.5 text-caption space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <span className="readout font-semibold text-ink truncate">
          GPU {gpu.index ?? "—"}
          {gpu.name ? ` · ${gpu.name}` : ""}
        </span>
        {xid > 0 ? <Badge tone="down">XID {xid}</Badge> : <Badge tone="neutral">XID 0</Badge>}
      </div>
      <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-ink-muted">
        <span>
          Util: <strong className="readout font-semibold text-ink">{fmtPct(gpu.util_pct)}</strong>
        </span>
        <span>
          VRAM:{" "}
          <strong className="readout font-semibold text-ink">
            {fmtVramMb(gpu.memory_used_mb)} / {fmtVramMb(gpu.memory_total_mb)}
          </strong>
        </span>
        <span>
          Temp:{" "}
          <strong className={cn("readout font-semibold", highTemp ? "text-warn" : "text-ink")}>
            {gpu.temp_c != null ? `${fmtNumber(gpu.temp_c)}°C` : "—"}
          </strong>
        </span>
        <span>
          Power:{" "}
          <strong className="readout font-semibold text-ink">
            {gpu.power_w != null ? `${Math.round(gpu.power_w)} W` : "—"}
          </strong>
        </span>
      </div>
    </div>
  );
}

function ConmanSection({
  isAdmin,
  data,
  isPending,
  isError,
  error,
  onRetry,
}: {
  isAdmin: boolean;
  data: ConmanFleetResponse | undefined;
  isPending: boolean;
  isError: boolean;
  error: unknown;
  onRetry: () => void;
}) {
  const [expandedAgentId, setExpandedAgentId] = useState<string | null>(null);
  const [activeHintScope, setActiveHintScope] = useState<{ key: string; workload?: string } | null>(
    null,
  );
  const [configOpen, setConfigOpen] = useState(false);
  const [detailScope, setDetailScope] = useState<{ key: string; workload?: string } | null>(null);

  return (
    <Panel>
      <PanelHeader
        icon={<Box aria-hidden />}
        title="Conman containers & Kubernetes scopes"
        description="Optional container host control, replica-group scaling and Kubernetes kubectl diagnostics."
        actions={
          <div className="flex items-center gap-2">
            {data?.configured ? (
              <Badge tone="ok">Connected</Badge>
            ) : data && !data.configured ? (
              <Badge tone="neutral">Unconfigured</Badge>
            ) : undefined}
            {isAdmin && (
              <Button size="sm" variant="secondary" onClick={() => setConfigOpen(true)}>
                <Settings className="size-3.5" aria-hidden /> Configure
              </Button>
            )}
          </div>
        }
      />

      {isPending && !data ? (
        <div className="p-4">
          <Skeleton className="h-20" />
        </div>
      ) : isError ? (
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-4 text-sm">
          <span className="text-ink-muted">
            Conman status unavailable (
            {error instanceof ApiError ? error.message : "upstream unreachable"}).
          </span>
          <Button size="sm" onClick={onRetry}>
            Retry
          </Button>
        </div>
      ) : !data?.configured ? (
        <div className="px-4 py-4 text-sm text-ink-muted">
          Conman integration is not configured. Set{" "}
          <code className="readout rounded bg-inset px-1.5 py-0.5 text-caption text-ink">
            CONMAN_URL
          </code>{" "}
          on the gateway to manage host containers, inspect Kubernetes scopes, and scale Swarm
          replica groups.
        </div>
      ) : (
        <div className="divide-y divide-hairline">
          {/* Hosts / Agents */}
          <div className="p-4 space-y-3">
            <h3 className="sign text-ink-muted">Conman hosts ({data.agents.length})</h3>
            {data.agents.length === 0 ? (
              <p className="text-caption text-ink-faint">No Conman agents registered.</p>
            ) : (
              <div className="space-y-2">
                {data.agents.map((agent: ConmanAgent, idx) => {
                  const agentId = String(agent.id ?? agent.agent_id ?? agent.name ?? idx);
                  const label = String(agent.name ?? agent.hostname ?? agentId);
                  const status = String(agent.status ?? agent.state ?? "unknown");
                  const isOpen = expandedAgentId === agentId;
                  return (
                    <div
                      key={agentId}
                      className="rounded-control border border-hairline bg-inset/30 p-3 space-y-2"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2 min-w-0">
                          <span className="font-semibold text-ink">{label}</span>
                          <span className="readout text-caption text-ink-faint">{agentId}</span>
                          <StatusBadge health={conmanItemHealth(status)} label={status} />
                          {agent.running_containers != null && (
                            <Badge tone="neutral">{String(agent.running_containers)} running</Badge>
                          )}
                        </div>
                        <Button
                          size="sm"
                          variant="secondary"
                          onClick={() => setExpandedAgentId(isOpen ? null : agentId)}
                        >
                          {isOpen ? "Hide containers" : "Containers"}
                        </Button>
                      </div>
                      {isOpen && <AgentContainersPanel agentId={agentId} isAdmin={isAdmin} />}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Kubernetes / Workload Scopes */}
          <div className="p-4 space-y-3">
            <h3 className="sign text-ink-muted">
              Kubernetes & workload scopes ({data.scopes.length})
            </h3>
            {data.scopes.length === 0 ? (
              <p className="text-caption text-ink-faint">No scopes reported by Conman.</p>
            ) : (
              <div className="space-y-2">
                {data.scopes.map((scope: ConmanScope, idx) => {
                  const key = String(scope.key ?? scope.id ?? scope.name ?? idx);
                  const workload = typeof scope.workload === "string" ? scope.workload : undefined;
                  const showingHints =
                    activeHintScope?.key === key && activeHintScope?.workload === workload;
                  return (
                    <div
                      key={key}
                      className="rounded-control border border-hairline bg-inset/30 p-3 space-y-2"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2 min-w-0">
                          <span className="readout font-semibold text-ink">
                            {String(scope.name ?? workload ?? key)}
                          </span>
                          {scope.namespace && (
                            <Badge tone="neutral">{String(scope.namespace)}</Badge>
                          )}
                          {scope.cluster && <Badge tone="neutral">{String(scope.cluster)}</Badge>}
                          {scope.status && (
                            <StatusBadge
                              health={conmanItemHealth(String(scope.status))}
                              label={String(scope.status)}
                            />
                          )}
                          {(scope.ready_replicas != null || scope.desired_replicas != null) && (
                            <span className="readout text-caption text-ink-muted">
                              {scope.ready_replicas ?? 0}/{scope.desired_replicas ?? "?"} ready
                            </span>
                          )}
                        </div>
                        <div className="flex items-center gap-1">
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => setDetailScope({ key, workload })}
                          >
                            Pods & actions
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() =>
                              setActiveHintScope(showingHints ? null : { key, workload })
                            }
                          >
                            <Terminal className="size-3.5" aria-hidden />
                            {showingHints ? "Hide kubectl hints" : "kubectl hints"}
                          </Button>
                        </div>
                      </div>
                      {showingHints && <KubectlHintsBox scopeKey={key} workload={workload} />}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Replica Groups / Swarm Scaling */}
          {data.replica_groups.length > 0 && (
            <div className="p-4 space-y-3">
              <h3 className="sign text-ink-muted">Replica groups ({data.replica_groups.length})</h3>
              <div className="grid gap-2 md:grid-cols-2">
                {data.replica_groups.map((grp, idx) => (
                  <ReplicaGroupCard
                    key={String(grp.id ?? grp.name ?? idx)}
                    group={grp}
                    isAdmin={isAdmin}
                  />
                ))}
              </div>
            </div>
          )}

          {/* Compose / Container Stacks */}
          <ConmanStacksSection isAdmin={isAdmin} />
        </div>
      )}
      <ConmanConfigDialog open={configOpen} onOpenChange={setConfigOpen} />
      <ScopeDetailModal
        target={detailScope}
        isAdmin={isAdmin}
        onClose={() => setDetailScope(null)}
      />
    </Panel>
  );
}

function AgentContainersPanel({ agentId, isAdmin }: { agentId: string; isAdmin: boolean }) {
  const containersQuery = useQuery(conmanAgentContainersQuery(agentId));
  const actionMut = useConmanContainerAction();
  const [pendingKey, setPendingKey] = useState<string | null>(null);
  const [logTarget, setLogTarget] = useState<{
    agentId: string;
    containerId: string;
    label?: string;
  } | null>(null);
  const [inspectTarget, setInspectTarget] = useState<{
    agentId: string;
    containerId: string;
    label?: string;
  } | null>(null);

  if (containersQuery.isPending) {
    return <Skeleton className="h-12" />;
  }
  if (containersQuery.isError) {
    return (
      <p className="text-caption text-down">
        Failed to load containers:{" "}
        {containersQuery.error instanceof ApiError
          ? containersQuery.error.message
          : "request error"}
      </p>
    );
  }
  const containers = containersQuery.data?.containers ?? [];
  if (containers.length === 0) {
    return <p className="text-caption text-ink-faint">No containers on this host.</p>;
  }

  const runAction = (containerId: string, action: ContainerAction) => {
    const key = `${containerId}:${action}`;
    setPendingKey(key);
    actionMut.mutate({ agentId, containerId, action }, { onSettled: () => setPendingKey(null) });
  };

  return (
    <div className="divide-y divide-hairline rounded-control border border-hairline bg-raised">
      {containers.map((c: ConmanContainer, idx) => {
        const cid = String(c.id ?? c.container_id ?? c.name ?? idx);
        const state = String(c.state ?? c.status ?? "unknown");
        return (
          <div key={cid} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="readout text-sm font-medium text-ink">
                  {String(c.name ?? cid)}
                </span>
                <StatusBadge health={conmanItemHealth(state)} label={state} />
                {c.health && <Badge tone="neutral">{String(c.health)}</Badge>}
              </div>
              {c.image && (
                <p className="readout truncate text-micro text-ink-faint">{String(c.image)}</p>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1">
              <Button
                size="sm"
                variant="ghost"
                onClick={() =>
                  setLogTarget({ agentId, containerId: cid, label: String(c.name ?? cid) })
                }
                aria-label={`Logs ${String(c.name ?? cid)}`}
              >
                <FileText className="size-3.5" aria-hidden /> Logs
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() =>
                  setInspectTarget({ agentId, containerId: cid, label: String(c.name ?? cid) })
                }
                aria-label={`Inspect ${String(c.name ?? cid)}`}
              >
                <Info className="size-3.5" aria-hidden /> Inspect
              </Button>
              {isAdmin && (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={actionMut.isPending}
                    loading={pendingKey === `${cid}:start`}
                    onClick={() => runAction(cid, "start")}
                    aria-label={`Start ${String(c.name ?? cid)}`}
                  >
                    <Play className="size-3.5" aria-hidden /> Start
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={actionMut.isPending}
                    loading={pendingKey === `${cid}:restart`}
                    onClick={() => runAction(cid, "restart")}
                    aria-label={`Restart ${String(c.name ?? cid)}`}
                  >
                    <RotateCw className="size-3.5" aria-hidden /> Restart
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={actionMut.isPending}
                    loading={pendingKey === `${cid}:stop`}
                    onClick={() => runAction(cid, "stop")}
                    aria-label={`Stop ${String(c.name ?? cid)}`}
                  >
                    <Square className="size-3.5" aria-hidden /> Stop
                  </Button>
                </>
              )}
            </div>
          </div>
        );
      })}
      <ContainerLogsDialog target={logTarget} onClose={() => setLogTarget(null)} />
      <ContainerInspectDialog target={inspectTarget} onClose={() => setInspectTarget(null)} />
    </div>
  );
}

function KubectlHintsBox({ scopeKey, workload }: { scopeKey: string; workload?: string }) {
  const hints = useQuery(conmanKubectlHintsQuery(scopeKey, workload));
  if (hints.isPending) return <Skeleton className="h-14" />;
  if (hints.isError) {
    return (
      <p className="text-caption text-down">
        Failed to fetch kubectl hints:{" "}
        {hints.error instanceof ApiError ? hints.error.message : "request error"}
      </p>
    );
  }
  return (
    <pre className="max-h-56 overflow-auto rounded-control bg-raised p-2.5 text-micro text-ink-muted whitespace-pre-wrap break-words border border-hairline">
      {JSON.stringify(hints.data, null, 2)}
    </pre>
  );
}

function ReplicaGroupCard({ group, isAdmin }: { group: ConmanReplicaGroup; isAdmin: boolean }) {
  const current = group.replicas ?? group.desired_replicas ?? group.ready_replicas ?? 1;
  const [replicasInput, setReplicasInput] = useState(String(current));
  const scaleMut = useConmanSwarmScale();

  const clusterId = typeof group.cluster_id === "string" ? group.cluster_id : undefined;
  const serviceId = typeof group.service_id === "string" ? group.service_id : undefined;
  const canScale = isAdmin && Boolean(clusterId && serviceId);

  return (
    <div className="rounded-control border border-hairline bg-inset/30 p-3 flex flex-wrap items-center justify-between gap-2">
      <div className="min-w-0">
        <p className="font-semibold text-ink truncate">
          {String(group.name ?? group.service ?? group.id ?? "Replica group")}
        </p>
        <p className="readout text-caption text-ink-muted">
          ready {group.ready_replicas ?? group.running ?? "—"} / desired{" "}
          {group.desired_replicas ?? group.replicas ?? "—"}
        </p>
      </div>
      {canScale && clusterId && serviceId && (
        <form
          className="flex items-center gap-1.5"
          onSubmit={(e) => {
            e.preventDefault();
            const parsed = Number.parseInt(replicasInput, 10);
            if (!Number.isFinite(parsed) || parsed < 0 || parsed > 100) return;
            scaleMut.mutate({ clusterId, serviceId, replicas: parsed });
          }}
        >
          <Input
            type="number"
            min={0}
            max={100}
            aria-label="Target replicas"
            value={replicasInput}
            onChange={(e) => setReplicasInput(e.target.value)}
            className="h-8 w-20"
          />
          <Button size="sm" type="submit" loading={scaleMut.isPending}>
            Scale
          </Button>
        </form>
      )}
    </div>
  );
}
