import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Cpu,
  RefreshCw,
  Server,
  ShieldAlert,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Badge, EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { cn } from "@/lib/cn";
import { ApiError } from "@/lib/errors";
import { fmtAge, fmtMs, fmtNumber, fmtPct } from "@/lib/format";
import {
  type FleetCapacityStatus,
  type FleetGpuDevice,
  type FleetGpuHost,
  type FleetModelRow,
  type FleetRecommendation,
  fleetControlQuery,
} from "./api";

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

export function FleetControlTab() {
  const fleet = useQuery(fleetControlQuery);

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
