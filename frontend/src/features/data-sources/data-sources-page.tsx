import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback } from "react";
import { Badge, Page, PageHeader } from "@/components/ui/page";
import { Tabs } from "@/components/ui/tabs";
import { obsSinksQuery } from "@/features/observability/api";
import { GpuHostAdmin, K8sAdmin, NodeHostAdmin } from "@/features/observability/host-admin";
import { LockedPanel } from "@/features/observability/locked";
import { LockedInline } from "@/features/observability/pro-gate";
import { IntegrationsTab } from "@/features/observability/tab-ops";
import type { ObsPayload } from "@/features/observability/types";
import { ConmanDataSourcePanel } from "@/features/observe/fleet-control/conman-panels";
import { serversQuery } from "@/features/servers/api";
import { atLeast, obsMode, useUIContext } from "@/features/session/api";

const route = getRouteApi("/_admin/data-sources");

const DATA_SOURCE_TABS = [
  { value: "gpu-hosts", label: "GPU hosts" },
  { value: "nodes", label: "Nodes" },
  { value: "clusters", label: "Clusters" },
  { value: "integrations", label: "Integrations" },
] as const;

export type DataSourcesTab = (typeof DATA_SOURCE_TABS)[number]["value"];

const EMPTY_OBS: ObsPayload = {
  generated_at: "",
  instance: "",
  replicas: [],
  scope: "replica",
  models: [],
  servers: [],
  groups: [],
  gpus: [],
  nodes: [],
  sinks: [],
  process: {},
};

export function DataSourcesPage() {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  // "live" (Community) keeps GPU hosts; nodes, clusters and export sinks are Pro.
  const mode = obsMode(ctx);
  const hasObs = mode === "full";
  const hasLive = mode !== "off";
  const gpuLimit = ctx.limits?.max_gpu_hosts;
  const gpuQuota =
    gpuLimit === undefined ? undefined : { used: ctx.usage?.gpu_hosts ?? 0, max: gpuLimit };
  const { tab: rawTab } = route.useSearch();
  const tab: DataSourcesTab = rawTab === "port-access" ? "gpu-hosts" : rawTab;
  const navigate = route.useNavigate();

  const servers = useQuery(serversQuery);
  const live = useQuery({
    ...obsSinksQuery,
    enabled: tab === "integrations" && hasObs,
    retry: false,
  });

  const setTab = useCallback(
    (next: DataSourcesTab) =>
      void navigate({ search: (s) => ({ ...s, tab: next }), replace: true }),
    [navigate],
  );

  const serverNames = (servers.data ?? []).map((s) => s.name);
  const obsData: ObsPayload = { ...EMPTY_OBS, ...(live.data ?? {}) };
  const locked = <LockedPanel tier={ctx.tier} />;
  const proOnly = (title: string, body: string) =>
    mode === "off" ? locked : <LockedInline title={title}>{body}</LockedInline>;

  return (
    <Page>
      <PageHeader
        title="Data sources"
        description="Configure GPU agents, node exporters, Kubernetes clusters and telemetry sinks."
        actions={!isAdmin && <Badge>Read-only · manager view</Badge>}
      />

      <Tabs
        value={tab}
        onValueChange={setTab}
        tabs={DATA_SOURCE_TABS}
        label="Data source sections"
      />

      <div role="tabpanel" aria-label={DATA_SOURCE_TABS.find((t) => t.value === tab)?.label}>
        {tab === "gpu-hosts" &&
          (hasLive ? (
            <GpuHostAdmin serverNames={serverNames} readOnly={!isAdmin} quota={gpuQuota} />
          ) : (
            locked
          ))}
        {tab === "nodes" &&
          (hasObs ? (
            <NodeHostAdmin readOnly={!isAdmin} />
          ) : (
            proOnly("Node hosts", "CPU, memory and disk per host need the Pro plan.")
          ))}
        {tab === "clusters" &&
          (hasObs ? (
            <div className="space-y-4">
              <K8sAdmin readOnly={!isAdmin} />
              <ConmanDataSourcePanel readOnly={!isAdmin} />
            </div>
          ) : (
            <div className="space-y-4">
              {proOnly("Kubernetes clusters", "Cluster workloads need the Pro plan.")}
              <ConmanDataSourcePanel readOnly={!isAdmin} />
            </div>
          ))}
        {tab === "integrations" &&
          (hasLive ? (
            <div className="space-y-4">
              <IntegrationsTab live={obsData} readOnly={!isAdmin} />
              <ConmanDataSourcePanel readOnly={!isAdmin} />
            </div>
          ) : (
            locked
          ))}
      </div>
    </Page>
  );
}
