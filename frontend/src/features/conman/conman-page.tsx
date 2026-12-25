import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import {
  Box,
  Container,
  FileText,
  Info,
  Layers,
  Play,
  RefreshCw,
  RotateCw,
  Server,
  Settings,
  Square,
  Terminal,
  Trash2,
} from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { Tabs } from "@/components/ui/tabs";
import {
  type ConmanAgent,
  type ConmanContainer,
  type ConmanReplicaGroup,
  type ConmanScope,
  type ConmanStack,
  type ContainerAction,
  conmanAgentContainersQuery,
  conmanConfigQuery,
  conmanFleetQuery,
  conmanKubectlHintsQuery,
  conmanStacksQuery,
  type StackAction,
  useConmanContainerAction,
  useConmanStackAction,
  useConmanSwarmScale,
  useTestConmanConfig,
} from "@/features/observe/fleet-control/api";
import {
  ConmanConfigDialog,
  ConmanDataSourcePanel,
  ContainerInspectDialog,
  ContainerLogsDialog,
  ScopeDetailModal,
} from "@/features/observe/fleet-control/conman-panels";
import { atLeast, useUIContext } from "@/features/session/api";
import { ApiError } from "@/lib/errors";
import { fmtNumber } from "@/lib/format";

const route = getRouteApi("/_admin/conman");

type ConmanTab = "stacks" | "servers" | "k8s" | "config";

const TABS: { value: ConmanTab; label: string }[] = [
  { value: "stacks", label: "Stacks" },
  { value: "servers", label: "Servers & containers" },
  { value: "k8s", label: "Kubernetes & Swarm" },
  { value: "config", label: "Configuration" },
];

function conmanItemHealth(rawStatus?: string): Health {
  const s = (rawStatus ?? "").toLowerCase();
  if (!s) return "unknown";
  if (["ok", "online", "healthy", "running", "ready", "active", "up"].some((w) => s.includes(w)))
    return "ok";
  if (
    ["warn", "degraded", "starting", "restarting", "pending", "partial"].some((w) => s.includes(w))
  )
    return "warn";
  if (["down", "offline", "error", "unhealthy", "failed", "dead"].some((w) => s.includes(w)))
    return "down";
  if (["stopped", "exited", "idle", "paused"].some((w) => s.includes(w))) return "idle";
  return "unknown";
}

function agentIdOf(agent: ConmanAgent, idx: number): string {
  return String(agent.id ?? agent.agent_id ?? agent.name ?? `agent-${idx}`);
}

function agentLabelOf(agent: ConmanAgent, idx: number): string {
  return String(agent.name ?? agent.hostname ?? agentIdOf(agent, idx));
}

export function ConmanPage() {
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const [configOpen, setConfigOpen] = useState(false);
  const [selectedServer, setSelectedServer] = useState("");

  const cfgQ = useQuery(conmanConfigQuery);
  const fleetQ = useQuery(conmanFleetQuery);
  const stacksQ = useQuery(conmanStacksQuery);
  const testMut = useTestConmanConfig();

  const fleet = fleetQ.data;
  const agents = fleet?.agents ?? [];
  const scopes = fleet?.scopes ?? [];
  const replicaGroups = fleet?.replica_groups ?? [];
  const stacks = stacksQ.data?.stacks ?? [];

  const configured = Boolean(cfgQ.data?.configured || fleet?.configured);
  const onlineAgents = agents.filter((a) =>
    ["ok", "online", "healthy", "active"].some((w) =>
      String(a.status ?? a.state ?? "")
        .toLowerCase()
        .includes(w),
    ),
  ).length;
  const runningStacks = stacks.filter((s) =>
    ["running", "active", "healthy", "up", "ok"].some((w) =>
      String(s.status ?? s.state ?? "")
        .toLowerCase()
        .includes(w),
    ),
  ).length;
  const totalContainers = agents.reduce((acc, a) => acc + (a.containers_count ?? 0), 0);

  const setTab = (next: string) => {
    void navigate({ search: (prev) => ({ ...prev, tab: next as ConmanTab }), replace: true });
  };

  const viewServerContainers = (agentId: string) => {
    setSelectedServer(agentId);
    setTab("servers");
  };

  return (
    <Page>
      <PageHeader
        title="Conman"
        description="Manage Docker/Podman/containerd stacks, per-server containers, Swarm services, and Kubernetes scopes."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {configured && (
              <Button
                size="sm"
                variant="secondary"
                loading={testMut.isPending}
                onClick={() => testMut.mutate()}
              >
                Test connection
              </Button>
            )}
            <Button
              size="sm"
              variant="secondary"
              loading={fleetQ.isFetching || stacksQ.isFetching}
              onClick={() => {
                void cfgQ.refetch();
                void fleetQ.refetch();
                void stacksQ.refetch();
              }}
            >
              <RefreshCw aria-hidden /> Refresh
            </Button>
            {isAdmin && (
              <Button size="sm" variant="primary" onClick={() => setConfigOpen(true)}>
                <Settings aria-hidden /> Configure
              </Button>
            )}
          </div>
        }
      />

      {/* Stack Dashboard KPI Summary */}
      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 sm:grid-cols-4">
        <Stat
          label="Servers / agents"
          value={configured ? `${fmtNumber(onlineAgents)} / ${fmtNumber(agents.length)}` : "—"}
          sub={configured ? "Online / registered" : "Not configured"}
        />
        <Stat
          label="Active stacks"
          value={
            configured && stacksQ.data?.supported
              ? `${fmtNumber(runningStacks)} / ${fmtNumber(stacks.length)}`
              : configured
                ? fmtNumber(stacks.length)
                : "—"
          }
          sub={stacksQ.data?.supported === false ? "Stacks API unsupported" : "Running / total"}
        />
        <Stat
          label="Containers"
          value={configured ? fmtNumber(totalContainers) : "—"}
          sub="Across connected servers"
        />
        <Stat
          label="K8s & Swarm"
          value={configured ? fmtNumber(scopes.length + replicaGroups.length) : "—"}
          sub={`${fmtNumber(scopes.length)} scopes · ${fmtNumber(replicaGroups.length)} replica groups`}
        />
      </dl>

      {!configured && !cfgQ.isPending && tab !== "config" ? (
        <Panel>
          <EmptyState
            icon={<Server aria-hidden />}
            title="Conman is not configured"
            action={
              isAdmin ? (
                <Button variant="primary" onClick={() => setConfigOpen(true)}>
                  Configure Conman
                </Button>
              ) : undefined
            }
          >
            Connect a <code>deziss/conman</code> server via <strong>Configure</strong> (or set{" "}
            <code className="readout text-ink">CONMAN_URL</code>) to view stacks and control
            containers, Swarm services, and Kubernetes scopes.
          </EmptyState>
        </Panel>
      ) : (
        <>
          <Tabs label="Conman sections" tabs={TABS} value={tab} onValueChange={setTab} />

          {tab === "stacks" && (
            <StacksDashboardTab
              agents={agents}
              stacks={stacks}
              supported={stacksQ.data?.supported}
              isPending={stacksQ.isPending}
              isError={stacksQ.isError}
              error={stacksQ.error}
              isAdmin={isAdmin}
              selectedServer={selectedServer}
              onSelectServer={setSelectedServer}
              onViewServerContainers={viewServerContainers}
            />
          )}

          {tab === "servers" && (
            <ServersContainersTab
              agents={agents}
              isPending={fleetQ.isPending}
              isError={fleetQ.isError}
              error={fleetQ.error}
              isAdmin={isAdmin}
              selectedServer={selectedServer}
              onSelectServer={setSelectedServer}
            />
          )}

          {tab === "k8s" && (
            <KubernetesSwarmTab
              scopes={scopes}
              replicaGroups={replicaGroups}
              isPending={fleetQ.isPending}
              isAdmin={isAdmin}
            />
          )}

          {tab === "config" && <ConmanDataSourcePanel readOnly={!isAdmin} />}
        </>
      )}

      <ConmanConfigDialog open={configOpen} onOpenChange={setConfigOpen} />
    </Page>
  );
}

function StacksDashboardTab({
  agents,
  stacks,
  supported,
  isPending,
  isError,
  error,
  isAdmin,
  selectedServer,
  onSelectServer,
  onViewServerContainers,
}: {
  agents: ConmanAgent[];
  stacks: ConmanStack[];
  supported?: boolean;
  isPending: boolean;
  isError: boolean;
  error: unknown;
  isAdmin: boolean;
  selectedServer: string;
  onSelectServer: (id: string) => void;
  onViewServerContainers: (agentId: string) => void;
}) {
  const [search, setSearch] = useState("");
  const stackMut = useConmanStackAction();
  const confirm = useConfirm();

  const agentNameById = useMemo(() => {
    const map = new Map<string, string>();
    agents.forEach((a, idx) => {
      map.set(agentIdOf(a, idx), agentLabelOf(a, idx));
    });
    return map;
  }, [agents]);

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return stacks.filter((s) => {
      const aid = String(s.agent_id ?? "default");
      if (selectedServer && aid !== selectedServer) return false;
      if (!q) return true;
      return `${s.name ?? ""} ${aid} ${agentNameById.get(aid) ?? ""} ${s.status ?? s.state ?? ""}`
        .toLowerCase()
        .includes(q);
    });
  }, [stacks, selectedServer, search, agentNameById]);

  const act = async (agentId: string, stackName: string, action: StackAction) => {
    if (action === "down" || action === "stop") {
      const ok = await confirm({
        title: `${action === "down" ? "Tear down" : "Stop"} stack ${stackName}?`,
        body: `This will ${action} stack ${stackName} on server ${agentNameById.get(agentId) ?? agentId}.`,
        confirmLabel: action === "down" ? "Tear down" : "Stop",
        danger: action === "down",
      });
      if (!ok) return;
    }
    stackMut.mutate({ agentId, stackName, action });
  };

  return (
    <Panel>
      <PanelHeader
        icon={<Layers />}
        title="Current stacks"
        description="View Compose/container stacks across all servers or filter down to a single server."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Select
              aria-label="Filter stacks by server"
              className="h-8 w-auto text-xs"
              value={selectedServer}
              onChange={(e) => onSelectServer(e.target.value)}
            >
              <option value="">All servers ({agents.length})</option>
              {agents.map((a, idx) => {
                const id = agentIdOf(a, idx);
                return (
                  <option key={id} value={id}>
                    {agentLabelOf(a, idx)}
                  </option>
                );
              })}
            </Select>
            <Input
              type="search"
              aria-label="Filter stacks"
              placeholder="Filter stacks…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="h-8 w-44 text-xs"
            />
          </div>
        }
      />
      {isPending ? (
        <div className="space-y-2 p-4">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      ) : isError ? (
        <p className="p-4 text-sm text-down">
          Could not load stacks ({error instanceof ApiError ? error.message : "upstream error"}).
        </p>
      ) : supported === false ? (
        <EmptyState title="Stacks endpoint not available">
          Your Conman instance does not expose the Compose stacks API yet. Use{" "}
          <strong>Servers &amp; containers</strong> to inspect and control workloads directly.
        </EmptyState>
      ) : filtered.length === 0 ? (
        <EmptyState title={selectedServer ? "No stacks on this server" : "No stacks found"}>
          {selectedServer
            ? "Pick another server or switch to Servers & containers to view standalone containers."
            : "Stacks managed by your connected Conman agents will appear here."}
        </EmptyState>
      ) : (
        <div className="grid gap-3 p-4 md:grid-cols-2">
          {filtered.map((s, idx) => {
            const name = String(s.name ?? `stack-${idx}`);
            const agentId = String(s.agent_id ?? "default");
            const state = String(s.status ?? s.state ?? "unknown");
            const serverLabel = agentNameById.get(agentId) ?? agentId;
            return (
              <div
                key={`${agentId}-${name}`}
                className="flex flex-col justify-between gap-3 rounded-panel border border-hairline bg-inset/40 p-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <Layers className="size-4 shrink-0 text-accent-fg" aria-hidden />
                      <span className="truncate font-semibold text-ink">{name}</span>
                    </div>
                    <p className="mt-1 text-caption text-ink-muted">
                      Server: <span className="readout text-ink">{serverLabel}</span>
                      {s.services != null ? ` · ${s.services} services` : ""}
                      {s.containers != null ? ` · ${s.containers} containers` : ""}
                    </p>
                  </div>
                  <StatusBadge health={conmanItemHealth(state)} label={state} />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-2.5">
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => onViewServerContainers(agentId)}
                  >
                    <Container aria-hidden /> View on server
                  </Button>
                  {isAdmin && (
                    <div className="flex flex-wrap items-center gap-1">
                      <Button
                        size="sm"
                        variant="ghost"
                        loading={stackMut.isPending}
                        onClick={() => void act(agentId, name, "start")}
                      >
                        <Play className="size-3.5" aria-hidden /> Start
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        loading={stackMut.isPending}
                        onClick={() => void act(agentId, name, "restart")}
                      >
                        <RotateCw className="size-3.5" aria-hidden /> Restart
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        loading={stackMut.isPending}
                        onClick={() => void act(agentId, name, "stop")}
                      >
                        <Square className="size-3.5" aria-hidden /> Stop
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        loading={stackMut.isPending}
                        onClick={() => void act(agentId, name, "down")}
                      >
                        <Trash2 className="size-3.5" aria-hidden /> Down
                      </Button>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </Panel>
  );
}

function ServersContainersTab({
  agents,
  isPending,
  isError,
  error,
  isAdmin,
  selectedServer,
  onSelectServer,
}: {
  agents: ConmanAgent[];
  isPending: boolean;
  isError: boolean;
  error: unknown;
  isAdmin: boolean;
  selectedServer: string;
  onSelectServer: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState<string | null>(selectedServer || null);

  const visibleAgents = useMemo(() => {
    if (!selectedServer) return agents;
    return agents.filter((a, idx) => agentIdOf(a, idx) === selectedServer);
  }, [agents, selectedServer]);

  return (
    <Panel>
      <PanelHeader
        icon={<Server />}
        title={`Connected servers (${visibleAgents.length})`}
        description="Inspect and control containers on each Conman host agent."
        actions={
          <Select
            aria-label="Filter servers"
            className="h-8 w-auto text-xs"
            value={selectedServer}
            onChange={(e) => {
              onSelectServer(e.target.value);
              setExpanded(e.target.value || null);
            }}
          >
            <option value="">All servers ({agents.length})</option>
            {agents.map((a, idx) => {
              const id = agentIdOf(a, idx);
              return (
                <option key={id} value={id}>
                  {agentLabelOf(a, idx)}
                </option>
              );
            })}
          </Select>
        }
      />
      {isPending ? (
        <div className="space-y-2 p-4">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
        </div>
      ) : isError ? (
        <p className="p-4 text-sm text-down">
          Could not load servers ({error instanceof ApiError ? error.message : "upstream error"}).
        </p>
      ) : visibleAgents.length === 0 ? (
        <EmptyState title="No Conman servers registered">
          Once a Conman host agent connects, its containers and stack controls will appear here.
        </EmptyState>
      ) : (
        <div className="divide-y divide-hairline">
          {visibleAgents.map((agent, idx) => {
            const id = agentIdOf(agent, idx);
            const name = agentLabelOf(agent, idx);
            const status = String(agent.status ?? agent.state ?? "unknown");
            const isOpen = expanded === id || visibleAgents.length === 1;
            return (
              <div key={id} className="p-4 space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Server className="size-4 text-accent-fg" aria-hidden />
                    <span className="font-semibold text-ink">{name}</span>
                    <StatusBadge health={conmanItemHealth(status)} label={status} />
                    {Boolean(agent.runtime) && (
                      <Badge tone="neutral">{String(agent.runtime)}</Badge>
                    )}
                    {agent.version && (
                      <span className="readout text-caption text-ink-faint">
                        v{String(agent.version)}
                      </span>
                    )}
                    {agent.containers_count != null && (
                      <span className="readout text-caption text-ink-muted">
                        {agent.containers_count} containers
                      </span>
                    )}
                  </div>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => setExpanded(isOpen && visibleAgents.length > 1 ? null : id)}
                  >
                    {isOpen ? "Hide containers" : "View containers"}
                  </Button>
                </div>
                {isOpen && <AgentContainersPanel agentId={id} isAdmin={isAdmin} />}
              </div>
            );
          })}
        </div>
      )}
    </Panel>
  );
}

function AgentContainersPanel({ agentId, isAdmin }: { agentId: string; isAdmin: boolean }) {
  const containersQuery = useQuery(conmanAgentContainersQuery(agentId));
  const actionMut = useConmanContainerAction();
  const [logsTarget, setLogsTarget] = useState<{
    agentId: string;
    containerId: string;
    name: string;
  } | null>(null);
  const [inspectTarget, setInspectTarget] = useState<{
    agentId: string;
    containerId: string;
    name: string;
  } | null>(null);

  if (containersQuery.isPending) return <Skeleton className="h-12 w-full" />;
  if (containersQuery.isError) {
    return (
      <p className="text-caption text-down">
        Could not load containers (
        {containersQuery.error instanceof Error ? containersQuery.error.message : "error"}).
      </p>
    );
  }
  const containers = containersQuery.data?.containers ?? [];
  if (containers.length === 0) {
    return <p className="text-caption text-ink-faint">No containers reported on this server.</p>;
  }

  const runAction = (containerId: string, action: ContainerAction) => {
    actionMut.mutate({ agentId, containerId, action });
  };

  return (
    <div className="space-y-2 border-t border-hairline pt-3">
      {containers.map((c: ConmanContainer, idx) => {
        const cid = String(c.id ?? c.container_id ?? c.name ?? `c-${idx}`);
        const cname = String(c.name ?? cid.slice(0, 12));
        const state = String(c.state ?? c.status ?? "unknown");
        return (
          <div
            key={cid}
            className="flex flex-wrap items-center justify-between gap-2 rounded-control border border-hairline bg-inset/40 px-3 py-2 text-xs"
          >
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <Box className="size-3.5 text-ink-muted" aria-hidden />
                <span className="readout font-medium text-ink">{cname}</span>
                <StatusBadge health={conmanItemHealth(state)} label={state} />
              </div>
              {c.image && <p className="readout mt-0.5 truncate text-ink-faint">{c.image}</p>}
            </div>
            <div className="flex flex-wrap items-center gap-1">
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setLogsTarget({ agentId, containerId: cid, name: cname })}
              >
                <FileText className="size-3.5" aria-hidden /> Logs
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setInspectTarget({ agentId, containerId: cid, name: cname })}
              >
                <Info className="size-3.5" aria-hidden /> Inspect
              </Button>
              {isAdmin && (
                <>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={actionMut.isPending}
                    onClick={() => runAction(cid, "start")}
                  >
                    <Play className="size-3.5" aria-hidden /> Start
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={actionMut.isPending}
                    onClick={() => runAction(cid, "restart")}
                  >
                    <RotateCw className="size-3.5" aria-hidden /> Restart
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={actionMut.isPending}
                    onClick={() => runAction(cid, "stop")}
                  >
                    <Square className="size-3.5" aria-hidden /> Stop
                  </Button>
                </>
              )}
            </div>
          </div>
        );
      })}
      <ContainerLogsDialog target={logsTarget} onClose={() => setLogsTarget(null)} />
      <ContainerInspectDialog target={inspectTarget} onClose={() => setInspectTarget(null)} />
    </div>
  );
}

function KubernetesSwarmTab({
  scopes,
  replicaGroups,
  isPending,
  isAdmin,
}: {
  scopes: ConmanScope[];
  replicaGroups: ConmanReplicaGroup[];
  isPending: boolean;
  isAdmin: boolean;
}) {
  const [hintsKey, setHintsKey] = useState<string | null>(null);
  const [detailTarget, setDetailTarget] = useState<{ key: string; name: string } | null>(null);

  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader
          icon={<Layers />}
          title={`Kubernetes scopes (${scopes.length})`}
          description="Inspect pods, view pod logs, scale workloads, and trigger rollout restarts."
        />
        {isPending ? (
          <div className="p-4">
            <Skeleton className="h-16 w-full" />
          </div>
        ) : scopes.length === 0 ? (
          <EmptyState title="No Kubernetes scopes reported">
            Connect a Kubernetes cluster in Conman to manage namespaces and workloads here.
          </EmptyState>
        ) : (
          <div className="divide-y divide-hairline">
            {scopes.map((scope: ConmanScope, idx) => {
              const key = String(scope.key ?? scope.id ?? scope.name ?? `scope-${idx}`);
              const label = String(scope.name ?? scope.namespace ?? key);
              const hintsOpen = hintsKey === key;
              return (
                <div key={key} className="p-4 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold text-ink">{label}</span>
                        {scope.namespace && <Badge tone="neutral">{scope.namespace}</Badge>}
                        {scope.status && (
                          <StatusBadge
                            health={conmanItemHealth(String(scope.status))}
                            label={String(scope.status)}
                          />
                        )}
                      </div>
                      <p className="readout text-caption text-ink-faint">{key}</p>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => setDetailTarget({ key, name: label })}
                      >
                        <Info aria-hidden /> Details
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => setHintsKey(hintsOpen ? null : key)}
                      >
                        <Terminal aria-hidden /> {hintsOpen ? "Hide kubectl" : "kubectl"}
                      </Button>
                    </div>
                  </div>
                  {hintsOpen && <KubectlHintsBox scopeKey={key} />}
                </div>
              );
            })}
          </div>
        )}
        <ScopeDetailModal
          target={detailTarget}
          isAdmin={isAdmin}
          onClose={() => setDetailTarget(null)}
        />
      </Panel>

      {replicaGroups.length > 0 && (
        <Panel>
          <PanelHeader
            title={`Swarm replica groups (${replicaGroups.length})`}
            description="Scale Docker Swarm services managed through Conman."
          />
          <div className="grid gap-3 p-4 md:grid-cols-2">
            {replicaGroups.map((group, idx) => (
              <ReplicaGroupCard
                key={String(group.id ?? group.service_id ?? idx)}
                group={group}
                isAdmin={isAdmin}
              />
            ))}
          </div>
        </Panel>
      )}
    </div>
  );
}

function KubectlHintsBox({ scopeKey, workload }: { scopeKey: string; workload?: string }) {
  const hints = useQuery(conmanKubectlHintsQuery(scopeKey, workload));
  if (hints.isPending) return <Skeleton className="h-10 w-full" />;
  if (hints.isError) return null;
  const items = hints.data?.commands ?? [];
  if (items.length === 0) return null;
  return (
    <div className="rounded-control border border-hairline bg-inset/60 p-2.5 text-caption">
      {items.map((cmd) => {
        const rec =
          typeof cmd === "object" && cmd !== null ? (cmd as Record<string, unknown>) : null;
        const text = typeof cmd === "string" ? cmd : String(rec?.command ?? rec?.cmd ?? "");
        return (
          <pre key={`${scopeKey}-${text}`} className="readout overflow-x-auto text-ink-muted">
            {text}
          </pre>
        );
      })}
    </div>
  );
}

function ReplicaGroupCard({ group, isAdmin }: { group: ConmanReplicaGroup; isAdmin: boolean }) {
  const scaleMut = useConmanSwarmScale();
  const [target, setTarget] = useState(String(group.replicas ?? 1));
  const clusterId = String(group.cluster_id ?? "");
  const serviceId = String(group.service_id ?? group.id ?? "");
  const label = String(group.name ?? serviceId);
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-control border border-hairline bg-inset/40 p-3 text-sm">
      <div>
        <p className="font-semibold text-ink">{label}</p>
        <p className="readout text-caption text-ink-muted">
          cluster {clusterId || "—"} · replicas {group.replicas ?? "—"}
        </p>
      </div>
      {isAdmin && clusterId && serviceId && (
        <div className="flex items-center gap-2">
          <Input
            type="number"
            min={0}
            aria-label={`Replicas for ${label}`}
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            className="h-8 w-20 text-xs"
          />
          <Button
            size="sm"
            variant="secondary"
            loading={scaleMut.isPending}
            onClick={() =>
              scaleMut.mutate({
                clusterId,
                serviceId,
                replicas: Math.max(0, Number.parseInt(target, 10) || 0),
              })
            }
          >
            Scale
          </Button>
        </div>
      )}
    </div>
  );
}
