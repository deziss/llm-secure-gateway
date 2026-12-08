import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useMemo } from "react";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs } from "@/components/ui/tabs";
import { obsLiveQuery } from "@/features/dashboard/fleet";
import { hasCap, useUIContext } from "@/features/session/api";
import { LockedPanel } from "./locked";
import { OBS_TABS, type ObsTab, resolveTab, visibleTabs } from "./logic";
import { AgentsTab } from "./tab-agents";
import { AlertsTab, PortAccessTab } from "./tab-alerts";
import { DeploymentsTab } from "./tab-deployments";
import { GatewayTab } from "./tab-gateway";
import { GpusTab, GroupsTab, InfrastructureTab } from "./tab-hardware";
import { ModelsTab } from "./tab-models";
import { IntegrationsTab, TracesTab } from "./tab-ops";
import type { ObsPayload } from "./types";
import { type ObsTransport, useObsStream } from "./use-obs-stream";

const route = getRouteApi("/_admin/observability");

const LIVE_LABEL: Record<ObsTransport, string> = {
  connecting: "connecting…",
  sse: "live · SSE",
  polling: "live · polling",
  paused: "paused (tab hidden)",
};

export function ObservabilityPage() {
  const ctx = useUIContext();
  const enabled = hasCap(ctx, "observability");
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();
  const visible = visibleTabs(ctx);
  const mappedTab: ObsTab = tab === "hardware" ? "gpus" : tab === "nodes" ? "infrastructure" : tab;
  const active = resolveTab(mappedTab, visible);

  const transport = useObsStream(enabled);
  const live = useQuery({
    ...obsLiveQuery,
    enabled,
    refetchInterval: transport === "polling" ? 5_000 : false,
  });
  const data = live.data as ObsPayload | undefined;

  const tabs = useMemo(
    () =>
      OBS_TABS.filter((t) => visible.includes(t.value)).map((t) => ({
        value: t.value,
        label: t.label,
      })),
    [visible],
  );

  if (!enabled) {
    return (
      <Page>
        <PageHeader title="Observability" description="Live model traffic, GPUs and traces." />
        <LockedPanel tier={ctx.tier} />
      </Page>
    );
  }

  const setTab = (value: ObsTab) =>
    navigate({ search: (s) => ({ ...s, tab: value }), replace: true });

  return (
    <Page>
      <PageHeader
        title="Observability"
        description="Live traffic, hardware, deployments and alerts for this gateway."
        actions={
          <>
            {data && <Badge>{data.scope === "cluster" ? "cluster" : "replica"}</Badge>}
            {data?.instance && <Badge>instance {data.instance}</Badge>}
            {data && data.replicas.length > 1 && <Badge>{data.replicas.length} replicas</Badge>}
            <span className="text-caption text-ink-muted" role="status" aria-live="polite">
              {LIVE_LABEL[transport]}
            </span>
          </>
        }
      />

      {live.isError && !data && (
        <EmptyState title="Live data is unavailable">
          The gateway did not return metrics. Retrying every few seconds.
        </EmptyState>
      )}

      <Tabs value={active} onValueChange={setTab} tabs={tabs} label="Observability sections" />

      {!data ? (
        !live.isError && (
          <div className="space-y-2">
            <Skeleton className="h-10" />
            <Skeleton className="h-40" />
          </div>
        )
      ) : (
        <div role="tabpanel" aria-label={OBS_TABS.find((t) => t.value === active)?.label}>
          <Body tab={active} live={data} />
        </div>
      )}
      {visible.length === 0 && (
        <p className="text-sm text-ink-muted">
          You do not have access to any observability section. Ask an admin for a manager role.
        </p>
      )}
    </Page>
  );
}

function Body({ tab, live }: { tab: ObsTab; live: ObsPayload }) {
  switch (tab) {
    case "models":
      return <ModelsTab live={live} />;
    case "groups":
      return <GroupsTab live={live} />;
    case "gpus":
      return <GpusTab live={live} />;
    case "infrastructure":
      return <InfrastructureTab live={live} />;
    case "deployments":
      return <DeploymentsTab live={live} />;
    case "gateway":
      return <GatewayTab live={live} />;
    case "traces":
      return <TracesTab />;
    case "integrations":
      return <IntegrationsTab live={live} />;
    case "alerts":
      return <AlertsTab />;
    case "agents":
      return <AgentsTab />;
    case "port-access":
      return <PortAccessTab />;
  }
}
