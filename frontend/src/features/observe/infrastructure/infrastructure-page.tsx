import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback, useMemo } from "react";
import type { AlignedData } from "uplot";
import { axis, smoothPath, token, UPlotChart } from "@/components/chart/uplot-chart";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs } from "@/components/ui/tabs";
import { gpuHistoryQuery } from "@/features/observability/api";
import { LockedPanel } from "@/features/observability/locked";
import { LockedInline, ProBadge } from "@/features/observability/pro-gate";
import { PortAccessTab } from "@/features/observability/tab-alerts";
import { DeploymentsTab } from "@/features/observability/tab-deployments";
import { GatewayTab } from "@/features/observability/tab-gateway";
import { GpusTab, InfrastructureTab } from "@/features/observability/tab-hardware";
import type { GpuHistoryHost } from "@/features/observability/types";
import { FleetControlTab } from "@/features/observe/fleet-control/fleet-control-tab";
import { LiveStatusBadge, useLiveTopic } from "@/features/observe/live/use-live-topic";
import { obsMode, useUIContext } from "@/features/session/api";
import { fmtNumber, parseUtc } from "@/lib/format";

const route = getRouteApi("/_admin/observe/infrastructure");

const INFRA_TABS = [
  { value: "fleet", label: "Control center" },
  { value: "gpus", label: "GPUs" },
  { value: "nodes", label: "Nodes" },
  { value: "deployments", label: "Deployments" },
  { value: "gateway", label: "Gateway" },
  { value: "port-access", label: "Port direct access traces" },
] as const;

export type InfraTab = (typeof INFRA_TABS)[number]["value"];

/** Tabs backed by stored or full-plan data; a live-only plan sees them locked. */
const PRO_TABS: readonly InfraTab[] = ["nodes", "deployments"];

const RANGES = [
  { value: "1h", label: "1h" },
  { value: "6h", label: "6h" },
  { value: "24h", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
] as const;

export type InfraRange = (typeof RANGES)[number]["value"];

const ts = (iso: string) => (parseUtc(iso)?.getTime() ?? 0) / 1000;

export function InfrastructurePage() {
  const ctx = useUIContext();
  const mode = obsMode(ctx);
  const enabled = mode !== "off";
  const liveOnly = mode === "live";
  const { tab, range } = route.useSearch();
  const navigate = route.useNavigate();
  const tabLocked = liveOnly && PRO_TABS.includes(tab);

  const live = useLiveTopic(
    liveOnly
      ? ["gpus", "process", "models", "servers"]
      : ["gpus", "nodes", "deployments", "process", "models", "servers"],
    { enabled },
  );
  const gpuHist = useQuery({
    ...gpuHistoryQuery(range),
    enabled: mode === "full" && (tab === "gpus" || tab === "nodes"),
  });
  const data = live.data;

  const setTab = useCallback(
    (next: InfraTab) => void navigate({ search: (s) => ({ ...s, tab: next }), replace: true }),
    [navigate],
  );
  const infraTabs = useMemo(
    () =>
      INFRA_TABS.map((t) =>
        liveOnly && PRO_TABS.includes(t.value)
          ? {
              value: t.value,
              label: (
                <>
                  {t.label} <ProBadge />
                </>
              ),
            }
          : t,
      ),
    [liveOnly],
  );
  const setRange = useCallback(
    (next: InfraRange) => void navigate({ search: (s) => ({ ...s, range: next }), replace: true }),
    [navigate],
  );

  const stats = useMemo(() => {
    const gpuHosts = data?.gpus ?? [];
    const gpuCount = gpuHosts.reduce((acc, h) => acc + h.gpus.length, 0);
    const nodeCount = data?.nodes.length ?? 0;
    const d = data?.deployments;
    const engines = d?.engines.length ?? 0;
    const containers = d?.containers.length ?? 0;
    const workloads = d ? d.clusters.reduce((acc, c) => acc + c.workloads.length, 0) : 0;
    return { gpuHosts: gpuHosts.length, gpuCount, nodeCount, engines, containers, workloads };
  }, [data]);

  const gpuHistoryHosts = useMemo(() => {
    const raw = gpuHist.data;
    if (!raw) return [];
    const list = raw.gpus ?? raw.hosts ?? [];
    return list.filter((h) => h.kind !== "node" && h.series.length > 0);
  }, [gpuHist.data]);

  const nodeHistoryHosts = useMemo(() => {
    const raw = gpuHist.data;
    if (!raw) return [];
    const list = raw.nodes ?? raw.hosts?.filter((h) => h.kind === "node") ?? [];
    return list.filter((h) => h.series.length > 0);
  }, [gpuHist.data]);

  if (!enabled) {
    return (
      <Page>
        <PageHeader
          title="Infrastructure"
          description="GPUs, host nodes, deployments and gateway process health."
        />
        <LockedPanel tier={ctx.tier} />
      </Page>
    );
  }

  return (
    <Page>
      <PageHeader
        title="Infrastructure"
        description="GPU hosts, compute nodes, inference deployments, gateway internals and direct port access traces."
        actions={
          <>
            {data && <Badge>{data.scope === "cluster" ? "cluster" : "replica"}</Badge>}
            {data?.instance && <Badge>instance {data.instance}</Badge>}
            <LiveStatusBadge ageSeconds={live.ageSeconds} mode={live.mode} />
            {mode === "full" && (tab === "gpus" || tab === "nodes") && (
              <Segmented label="History range" value={range} options={RANGES} onChange={setRange} />
            )}
          </>
        }
      />

      {live.isError && !data && (
        <EmptyState title="Live data is unavailable">
          The gateway did not return infrastructure metrics. Retrying every few seconds.
        </EmptyState>
      )}

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-3 lg:grid-cols-6">
        <Stat label="GPU hosts" value={data ? fmtNumber(stats.gpuHosts) : "—"} />
        <Stat label="GPUs" value={data ? fmtNumber(stats.gpuCount) : "—"} />
        {!liveOnly && (
          <>
            <Stat label="Node hosts" value={data ? fmtNumber(stats.nodeCount) : "—"} />
            <Stat label="Inference engines" value={data ? fmtNumber(stats.engines) : "—"} />
            <Stat label="Docker containers" value={data ? fmtNumber(stats.containers) : "—"} />
            <Stat label="K8s workloads" value={data ? fmtNumber(stats.workloads) : "—"} />
          </>
        )}
      </dl>

      <Tabs value={tab} onValueChange={setTab} tabs={infraTabs} label="Infrastructure sections" />

      {tab === "fleet" ? (
        <div role="tabpanel" aria-label={INFRA_TABS.find((t) => t.value === tab)?.label}>
          <FleetControlTab />
        </div>
      ) : tab === "port-access" ? (
        <div role="tabpanel" aria-label={INFRA_TABS.find((t) => t.value === tab)?.label}>
          <PortAccessTab />
        </div>
      ) : tabLocked ? (
        <div role="tabpanel" aria-label={INFRA_TABS.find((t) => t.value === tab)?.label}>
          <LockedInline title={tab === "nodes" ? "Node hosts" : "Deployments"}>
            {tab === "nodes"
              ? "CPU, memory and disk per host need the Pro plan."
              : "Inference engines, containers and Kubernetes workloads need the Pro plan."}
          </LockedInline>
        </div>
      ) : !data ? (
        !live.isError && (
          <div className="space-y-2">
            <Skeleton className="h-10" />
            <Skeleton className="h-48" />
          </div>
        )
      ) : (
        <div role="tabpanel" aria-label={INFRA_TABS.find((t) => t.value === tab)?.label}>
          {tab === "gpus" && (
            <div className="space-y-4">
              <GpusTab live={data} showAdmin={false} />
              {liveOnly && (
                <LockedInline title="GPU history">
                  Utilisation and memory over time need the Pro plan.
                </LockedInline>
              )}
              {gpuHistoryHosts.length > 0 && (
                <div className="grid gap-4 lg:grid-cols-2">
                  {gpuHistoryHosts.map((h, i) => (
                    <GpuHistoryPanel
                      key={`${hostLabel(h)}-${h.gpu_index ?? i}`}
                      host={h}
                      timeframe={range}
                    />
                  ))}
                </div>
              )}
            </div>
          )}
          {tab === "nodes" && (
            <div className="space-y-4">
              <InfrastructureTab live={data} showAdmin={false} />
              {nodeHistoryHosts.length > 0 && (
                <div className="grid gap-4 lg:grid-cols-2">
                  {nodeHistoryHosts.map((h) => (
                    <NodeHistoryPanel key={hostLabel(h)} host={h} timeframe={range} />
                  ))}
                </div>
              )}
            </div>
          )}
          {tab === "deployments" && <DeploymentsTab live={data} showAdmin={false} />}
          {tab === "gateway" && <GatewayTab live={data} />}
        </div>
      )}
    </Page>
  );
}

function hostLabel(host: GpuHistoryHost): string {
  return host.host || host.name || "Unknown host";
}

function gpuHostTitle(host: GpuHistoryHost): string {
  const base = hostLabel(host);
  return host.gpu_index != null ? `${base} · GPU ${host.gpu_index}` : base;
}

function GpuHistoryPanel({ host, timeframe }: { host: GpuHistoryHost; timeframe: string }) {
  const titleName = gpuHostTitle(host);
  const data = useMemo<AlignedData>(
    () => [
      host.series.map((p) => ts(p.timestamp)),
      host.series.map((p) => p.util_avg ?? p.gpu_util_avg_pct ?? null),
      host.series.map((p) => p.mem_pct_avg ?? p.vram_pct ?? null),
    ],
    [host.series],
  );
  return (
    <Panel>
      <PanelHeader
        title={`${titleName} · GPU history (${timeframe})`}
        description="Average GPU compute and VRAM utilisation (%)."
      />
      <div className="p-4">
        <UPlotChart
          data={data}
          height={200}
          label={`GPU utilisation and VRAM history for ${titleName}`}
          build={() => ({
            legend: { show: true, live: true },
            cursor: { points: { show: false } },
            scales: { x: { time: true }, y: { range: [0, 100] } },
            axes: [axis(), axis({ size: 48, values: (_u, v) => v.map((n) => `${n}%`) })],
            series: [
              {},
              {
                label: "GPU util %",
                stroke: token("chart-1"),
                width: 2,
                paths: smoothPath,
                points: { show: false },
                spanGaps: true,
              },
              {
                label: "VRAM %",
                stroke: token("chart-4"),
                width: 2,
                paths: smoothPath,
                points: { show: false },
                spanGaps: true,
              },
            ],
          })}
        />
      </div>
    </Panel>
  );
}

function NodeHistoryPanel({ host, timeframe }: { host: GpuHistoryHost; timeframe: string }) {
  const titleName = hostLabel(host);
  const data = useMemo<AlignedData>(
    () => [
      host.series.map((p) => ts(p.timestamp)),
      host.series.map((p) => p.cpu_avg ?? p.cpu_pct ?? null),
      host.series.map((p) => p.mem_pct_avg ?? p.mem_used_pct ?? null),
    ],
    [host.series],
  );
  return (
    <Panel>
      <PanelHeader
        title={`${titleName} · Node history (${timeframe})`}
        description="CPU and memory utilisation (%)."
      />
      <div className="p-4">
        <UPlotChart
          data={data}
          height={200}
          label={`CPU and memory history for ${titleName}`}
          build={() => ({
            legend: { show: true, live: true },
            cursor: { points: { show: false } },
            scales: { x: { time: true }, y: { range: [0, 100] } },
            axes: [axis(), axis({ size: 48, values: (_u, v) => v.map((n) => `${n}%`) })],
            series: [
              {},
              {
                label: "CPU %",
                stroke: token("chart-3"),
                width: 2,
                paths: smoothPath,
                points: { show: false },
                spanGaps: true,
              },
              {
                label: "Memory %",
                stroke: token("chart-4"),
                width: 2,
                paths: smoothPath,
                points: { show: false },
                spanGaps: true,
              },
            ],
          })}
        />
      </div>
    </Panel>
  );
}
