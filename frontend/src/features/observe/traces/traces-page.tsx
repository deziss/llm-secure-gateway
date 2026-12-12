import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback, useMemo } from "react";
import { Page, PageHeader, Stat } from "@/components/ui/page";
import { Tabs } from "@/components/ui/tabs";
import { agentSummaryQuery, tracesQuery } from "@/features/observability/api";
import { LockedPanel } from "@/features/observability/locked";
import { AgentsTab } from "@/features/observability/tab-agents";
import { TracesTab } from "@/features/observability/tab-ops";
import { hasCap, useUIContext } from "@/features/session/api";
import { fmtNumber } from "@/lib/format";

const route = getRouteApi("/_admin/observe/traces");

const TRACES_TABS = [
  { value: "live", label: "Live traces" },
  { value: "agents", label: "Agent intelligence" },
] as const;

export type TracesTabValue = (typeof TRACES_TABS)[number]["value"];

export function TracesPage() {
  const ctx = useUIContext();
  const enabled = hasCap(ctx, "observability");
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();

  const traces = useQuery({ ...tracesQuery, enabled });
  const agentSummary = useQuery({ ...agentSummaryQuery(1), enabled });

  const setTab = useCallback(
    (next: TracesTabValue) =>
      void navigate({ search: (s) => ({ ...s, tab: next }), replace: true }),
    [navigate],
  );

  const stats = useMemo(() => {
    const list = traces.data ?? [];
    const errors = list.filter((t) => t.status_code >= 400 || t.error_type).length;
    const cacheHits = list.filter((t) => t.cache_hit).length;
    return {
      total: list.length,
      errors,
      cacheHits,
      activeRuns: agentSummary.data?.active_runs ?? null,
      runs1h: agentSummary.data?.runs_1h ?? null,
    };
  }, [traces.data, agentSummary.data]);

  if (!enabled) {
    return (
      <Page>
        <PageHeader title="Traces" description="Live request waterfalls and agent run telemetry." />
        <LockedPanel tier={ctx.tier} title="Traces & agent runs">
          Request waterfalls and agent run telemetry are part of the Pro plan.
        </LockedPanel>
      </Page>
    );
  }

  return (
    <Page>
      <PageHeader
        title="Traces"
        description="Per-request timing waterfalls, cache hits and multi-step agent runs."
      />

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 md:grid-cols-4">
        <Stat
          label="Recent traces"
          value={traces.data ? fmtNumber(stats.total) : "—"}
          sub={traces.data ? `${stats.cacheHits} cache hits` : undefined}
        />
        <Stat label="Errors in buffer" value={traces.data ? fmtNumber(stats.errors) : "—"} />
        <Stat
          label="Active agent runs"
          value={stats.activeRuns == null ? "—" : fmtNumber(stats.activeRuns)}
        />
        <Stat
          label="Agent runs (1 h)"
          value={stats.runs1h == null ? "—" : fmtNumber(stats.runs1h)}
        />
      </dl>

      <Tabs value={tab} onValueChange={setTab} tabs={TRACES_TABS} label="Traces sections" />

      <div role="tabpanel" aria-label={TRACES_TABS.find((t) => t.value === tab)?.label}>
        {tab === "live" ? <TracesTab /> : <AgentsTab />}
      </div>
    </Page>
  );
}
