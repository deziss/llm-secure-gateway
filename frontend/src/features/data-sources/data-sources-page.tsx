import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback } from "react";
import { Badge, Page, PageHeader } from "@/components/ui/page";
import { Tabs } from "@/components/ui/tabs";
import { obsSinksQuery } from "@/features/observability/api";
import { GpuHostAdmin, K8sAdmin, NodeHostAdmin } from "@/features/observability/host-admin";
import { LockedPanel } from "@/features/observability/locked";
import { PortAccessTab } from "@/features/observability/tab-alerts";
import { IntegrationsTab } from "@/features/observability/tab-ops";
import type { ObsPayload } from "@/features/observability/types";
import { serversQuery } from "@/features/servers/api";
import { atLeast, hasCap, useUIContext } from "@/features/session/api";

const route = getRouteApi("/_admin/data-sources");

const DATA_SOURCE_TABS = [
  { value: "gpu-hosts", label: "GPU hosts" },
  { value: "nodes", label: "Nodes" },
  { value: "clusters", label: "Clusters" },
  { value: "integrations", label: "Integrations" },
  { value: "port-access", label: "Port access" },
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
  const hasObs = hasCap(ctx, "observability");
  const { tab } = route.useSearch();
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

  return (
    <Page>
      <PageHeader
        title="Data sources"
        description="Configure GPU agents, node exporters, Kubernetes clusters, telemetry sinks and port access checks."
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
          (hasObs ? <GpuHostAdmin serverNames={serverNames} readOnly={!isAdmin} /> : locked)}
        {tab === "nodes" && (hasObs ? <NodeHostAdmin readOnly={!isAdmin} /> : locked)}
        {tab === "clusters" && (hasObs ? <K8sAdmin readOnly={!isAdmin} /> : locked)}
        {tab === "integrations" && <IntegrationsTab live={obsData} readOnly={!isAdmin} />}
        {tab === "port-access" && (hasObs ? <PortAccessTab /> : locked)}
      </div>
    </Page>
  );
}
