import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";

export type FleetCapacityStatus = "optimal" | "constrained" | "saturated" | "degraded";
export type FleetRecSeverity = "critical" | "warn" | "info";

export interface FleetControlSummary {
  hosts: number;
  gpus_total: number;
  vram_total_gib: number;
  vram_used_gib: number;
  vram_free_gib: number;
  servers_total: number;
  servers_healthy: number;
  models_total: number;
  models_saturated: number;
  active_quarantines: number;
  open_circuits: number;
  total_tok_s: number;
  total_waiting: number;
  total_running: number;
}

export interface FleetGpuDevice {
  index: number | string | null;
  name: string | null;
  vendor: string | null;
  uuid: string | null;
  util_pct: number | null;
  memory_used_mb: number | null;
  memory_total_mb: number | null;
  temp_c: number | null;
  power_w: number | null;
  xid_errors: number | null;
  ecc_dbe: number | null;
}

export interface FleetGpuHost {
  name: string;
  status: string;
  source: string | null;
  error: string | null;
  gpu_count: number;
  vram_used_gib: number;
  vram_total_gib: number;
  vram_headroom_pct: number | null;
  avg_util_pct: number | null;
  gpus: FleetGpuDevice[];
}

export interface FleetModelServer {
  name: string;
  server_type: string;
  status: string;
  circuit_state: string;
  quarantined: boolean;
  kv_cache_pct: number | null;
  running: number | null;
  waiting: number | null;
  tok_s: number | null;
  rps: number | null;
}

export interface FleetModelRow {
  model: string;
  servers: FleetModelServer[];
  replicas: number;
  healthy_replicas: number;
  degraded_replicas: number;
  kv_cache_pct: number | null;
  waiting: number;
  running: number;
  queue_depth: number;
  ttft_p50_ms: number | null;
  ttft_p95_ms: number | null;
  tok_s: number | null;
  tps: number | null;
  rps: number;
  vram_allocated_mb: number;
  quarantined: boolean;
  quarantine_reason: string | null;
  quarantine_remaining_s: number | null;
  k8s_ready_replicas: number | null;
  k8s_desired_replicas: number | null;
  estimated_max_concurrent_agents: number | null;
  headroom_pct: number | null;
  capacity_status: FleetCapacityStatus;
}

export interface FleetRecommendation {
  severity: FleetRecSeverity;
  code: string;
  target: string;
  message: string;
  action: string;
}

export interface FleetControlSnapshot {
  generated_at: string;
  summary: FleetControlSummary;
  gpu_hosts: FleetGpuHost[];
  process_allocations: unknown[];
  models: FleetModelRow[];
  servers: unknown[];
  recommendations: FleetRecommendation[];
}

export interface ConmanAgent {
  id?: string;
  agent_id?: string;
  name?: string;
  hostname?: string;
  status?: string;
  state?: string;
  url?: string;
  containers_count?: number;
  running_containers?: number;
  version?: string;
  [key: string]: unknown;
}

export interface ConmanScope {
  key?: string;
  id?: string;
  name?: string;
  cluster?: string;
  namespace?: string;
  workload?: string;
  kind?: string;
  ready_replicas?: number;
  desired_replicas?: number;
  replicas?: number;
  status?: string;
  [key: string]: unknown;
}

export interface ConmanReplicaGroup {
  id?: string;
  name?: string;
  cluster_id?: string;
  cluster?: string;
  service_id?: string;
  service?: string;
  replicas?: number;
  desired_replicas?: number;
  ready_replicas?: number;
  running?: number;
  status?: string;
  [key: string]: unknown;
}

export interface ConmanFleetResponse {
  configured: boolean;
  agents: ConmanAgent[];
  scopes: ConmanScope[];
  replica_groups: ConmanReplicaGroup[];
}

export interface ConmanContainer {
  id?: string;
  container_id?: string;
  name?: string;
  image?: string;
  state?: string;
  status?: string;
  health?: string;
  [key: string]: unknown;
}

export interface ConmanContainersResponse {
  agent_id: string;
  containers: ConmanContainer[];
}

export interface ConmanKubectlHintsResponse {
  key?: string;
  hints?: unknown;
  commands?: unknown[];
  pod?: string;
  workload?: string;
  [key: string]: unknown;
}

export interface ConmanConfigResponse {
  configured: boolean;
  url: string;
  has_api_key: boolean;
  has_master_key: boolean;
  timeout_s: number;
  auto_remediate_enabled: boolean;
  remediate_cooldown_s: number;
  source: "db" | "env" | "unset" | (string & {});
}

export interface ConmanContainerLogsResponse {
  agent_id: string;
  container_id: string;
  tail: number;
  lines: string[];
}

export interface ConmanStack {
  name?: string;
  agent_id?: string;
  status?: string;
  state?: string;
  services?: number;
  [key: string]: unknown;
}

export interface ConmanStacksResponse {
  configured: boolean;
  supported: boolean;
  stacks: ConmanStack[];
}

export interface ConmanScopeDetailResponse {
  key?: string;
  pods?: Array<{
    name?: string;
    status?: string;
    phase?: string;
    restarts?: number;
    node?: string;
    [key: string]: unknown;
  }>;
  events?: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface ConmanFleetLink {
  server: string;
  gpu_host?: string | null;
  agent_id?: string | null;
  container_id?: string | null;
  container_name?: string | null;
  scope_key?: string | null;
  scope_workload?: string | null;
}

export interface ConmanLinksResponse {
  configured: boolean;
  links: ConmanFleetLink[];
}

export type ContainerAction = "start" | "stop" | "restart";
export type StackAction = "up" | "start" | "stop" | "restart" | "down";
export type K8sAction = "scale" | "restart" | "delete_pod";

export const fleetControlQuery = queryOptions({
  queryKey: ["observability", "fleet-control"],
  queryFn: () => api<FleetControlSnapshot>("/admin/observability/fleet-control"),
  refetchInterval: 5_000,
});

export const conmanConfigQuery = queryOptions({
  queryKey: ["conman", "config"],
  queryFn: () => api<ConmanConfigResponse>("/admin/conman/config"),
  retry: false,
});

export const conmanFleetQuery = queryOptions({
  queryKey: ["conman", "fleet"],
  queryFn: () => api<ConmanFleetResponse>("/admin/conman/fleet"),
  refetchInterval: 15_000,
  retry: false,
});

export const conmanStacksQuery = queryOptions({
  queryKey: ["conman", "stacks"],
  queryFn: () => api<ConmanStacksResponse>("/admin/conman/stacks"),
  retry: false,
});

export const conmanLinksQuery = queryOptions({
  queryKey: ["conman", "links"],
  queryFn: () => api<ConmanLinksResponse>("/admin/conman/links"),
  staleTime: 15_000,
  retry: false,
});

export const conmanAgentContainersQuery = (agentId: string) =>
  queryOptions({
    queryKey: ["conman", "agent-containers", agentId],
    queryFn: () =>
      api<ConmanContainersResponse>(
        `/admin/conman/agents/${encodeURIComponent(agentId)}/containers`,
      ),
    retry: false,
  });

export const conmanContainerLogsQuery = (agentId: string, containerId: string, tail = 200) =>
  queryOptions({
    queryKey: ["conman", "container-logs", agentId, containerId, tail],
    queryFn: () =>
      api<ConmanContainerLogsResponse>(
        `/admin/conman/agents/${encodeURIComponent(agentId)}/containers/${encodeURIComponent(containerId)}/logs?tail=${tail}`,
      ),
    retry: false,
  });

export const conmanContainerInspectQuery = (agentId: string, containerId: string) =>
  queryOptions({
    queryKey: ["conman", "container-inspect", agentId, containerId],
    queryFn: () =>
      api<Record<string, unknown>>(
        `/admin/conman/agents/${encodeURIComponent(agentId)}/containers/${encodeURIComponent(containerId)}/inspect`,
      ),
    retry: false,
  });

export const conmanScopeDetailQuery = (key: string) =>
  queryOptions({
    queryKey: ["conman", "scope-detail", key],
    queryFn: () =>
      api<ConmanScopeDetailResponse>(`/admin/conman/scopes/detail?key=${encodeURIComponent(key)}`),
    retry: false,
  });

export const conmanScopePodLogsQuery = (key: string, pod: string, tail = 200) =>
  queryOptions({
    queryKey: ["conman", "scope-logs", key, pod, tail],
    queryFn: () =>
      api<{ key: string; pod: string; tail: number; lines: string[] }>(
        `/admin/conman/scopes/logs?key=${encodeURIComponent(key)}&pod=${encodeURIComponent(pod)}&tail=${tail}`,
      ),
    retry: false,
  });

export const conmanKubectlHintsQuery = (key: string, workload?: string) => {
  const p = new URLSearchParams({ key });
  if (workload) p.set("workload", workload);
  return queryOptions({
    queryKey: ["conman", "kubectl-hints", key, workload ?? ""],
    queryFn: () =>
      api<ConmanKubectlHintsResponse>(`/admin/conman/scopes/kubectl-hints?${p.toString()}`),
    retry: false,
  });
};

export function useUpdateConmanConfig() {
  return useApiMutation(
    (body: {
      url?: string;
      api_key?: string;
      master_key?: string;
      timeout_s?: number;
      auto_remediate_enabled?: boolean;
      remediate_cooldown_s?: number;
      clear?: boolean;
    }) => api<ConmanConfigResponse>("/admin/conman/config", { method: "PUT", body }),
    {
      success: "Conman configuration updated",
      invalidate: [
        ["conman", "config"],
        ["conman", "fleet"],
        ["conman", "stacks"],
        ["conman", "links"],
      ],
    },
  );
}

export function useTestConmanConfig() {
  return useApiMutation(
    () =>
      api<{ configured: boolean; reachable: boolean; health?: Record<string, unknown> }>(
        "/admin/conman/test",
        { method: "POST", body: {} },
      ),
    {
      success: (res) =>
        res.reachable ? "Conman connection succeeded" : "Conman integration is unconfigured",
    },
  );
}

export function useConmanContainerAction() {
  return useApiMutation(
    ({
      agentId,
      containerId,
      action,
    }: {
      agentId: string;
      containerId: string;
      action: ContainerAction;
    }) =>
      api<Record<string, unknown>>(
        `/admin/conman/agents/${encodeURIComponent(agentId)}/containers/${encodeURIComponent(containerId)}/${action}`,
        { method: "POST", body: {} },
      ),
    {
      success: (_res, vars) => `Container ${vars.action} requested`,
      invalidate: [
        ["conman", "fleet"],
        ["conman", "agent-containers"],
      ],
    },
  );
}

export function useConmanStackAction() {
  return useApiMutation(
    ({ agentId, stackName, action }: { agentId: string; stackName: string; action: StackAction }) =>
      api<Record<string, unknown>>(
        `/admin/conman/agents/${encodeURIComponent(agentId)}/stacks/${encodeURIComponent(stackName)}/${action}`,
        { method: "POST", body: {} },
      ),
    {
      success: (_res, vars) => `Stack ${vars.stackName} ${vars.action} requested`,
      invalidate: [
        ["conman", "stacks"],
        ["conman", "fleet"],
      ],
    },
  );
}

export function useConmanK8sAction() {
  return useApiMutation(
    ({
      action,
      key,
      workload,
      replicas,
    }: {
      action: K8sAction;
      key: string;
      workload: string;
      replicas?: number;
    }) =>
      api<Record<string, unknown>>(`/admin/conman/scopes/workloads/${action}`, {
        method: "POST",
        body: { key, workload, replicas },
      }),
    {
      success: (_res, vars) => `Kubernetes ${vars.action} requested for ${vars.workload}`,
      invalidate: [
        ["conman", "fleet"],
        ["conman", "scope-detail"],
      ],
    },
  );
}

export function useConmanSwarmScale() {
  return useApiMutation(
    ({
      clusterId,
      serviceId,
      replicas,
    }: {
      clusterId: string;
      serviceId: string;
      replicas: number;
    }) =>
      api<Record<string, unknown>>(
        `/admin/conman/swarm/clusters/${encodeURIComponent(clusterId)}/services/${encodeURIComponent(serviceId)}/scale`,
        { method: "POST", body: { replicas } },
      ),
    {
      success: (_res, vars) => `Scaled service to ${vars.replicas} replica(s)`,
      invalidate: [["conman", "fleet"]],
    },
  );
}
