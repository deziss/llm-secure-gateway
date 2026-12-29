import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type ContextMode = "off" | "observe" | "clear_tools" | "compact" | "hybrid";

export interface ContextConfig {
  blob_min_bytes: number;
  keep_recent_tool_pairs: number;
  keep_recent_turns: number;
  bg_summary_pct: number;
  compact_trigger_pct: number;
  target_pct: number;
  summary_model: string;
  embedding_model: string;
  tokenize_enabled: boolean;
  isolate_agents?: boolean;
}

export type ContextOverrideKey =
  | "mode"
  | "isolate_agents"
  | "blob_min_bytes"
  | "keep_recent_tool_pairs"
  | "keep_recent_turns"
  | "bg_summary_pct"
  | "compact_trigger_pct"
  | "target_pct"
  | "summary_model"
  | "embedding_model"
  | "tokenize_enabled";

export type ContextOverrideConfig = Partial<
  Record<ContextOverrideKey, string | number | boolean | null>
>;

export type ContextConfigSource =
  | "global"
  | "project"
  | "api_key"
  | "key"
  | "user"
  | "agent"
  | "legacy_policy";

export type ContextLayerName = "global" | "project" | "api_key" | "user" | "agent";

export type ContextLayerState = "inherit" | "partial" | "active" | "off";

export type ContextInheritanceMap = Partial<
  Record<
    ContextLayerName | "key",
    ContextLayerState | { state?: ContextLayerState; status?: ContextLayerState }
  >
>;

export type ContextEffectiveConfig = ContextConfig & {
  mode: ContextMode;
  isolate_agents: boolean;
};

export interface ContextEffectiveResponse {
  global: ContextEffectiveConfig;
  project: ContextOverrideConfig;
  key: ContextOverrideConfig;
  effective: ContextEffectiveConfig;
  sources: Partial<Record<ContextOverrideKey, ContextConfigSource>>;
  owner_id: string;
  project_name?: string | null;
  prefix?: string | null;
}

export interface ContextProjectOverrideItem {
  owner_id: string;
  project_name?: string | null;
  owner_type?: string | null;
  config: ContextOverrideConfig;
  updated_at?: string | null;
}

export interface ContextKeyOverrideItem {
  prefix: string;
  owner_id: string;
  project_name?: string | null;
  is_active?: boolean;
  config: ContextOverrideConfig;
  updated_at?: string | null;
}

export interface ContextOverridesResponse {
  projects: ContextProjectOverrideItem[];
  keys: ContextKeyOverrideItem[];
}

export interface ContextEffectivePolicyParams {
  owner_id?: string;
  key_prefix?: string;
  user_id?: string;
  agent_id?: string;
}

export interface ContextEffectivePolicyResponse {
  global: ContextEffectiveConfig;
  project?: ContextOverrideConfig | null;
  api_key?: ContextOverrideConfig | null;
  key?: ContextOverrideConfig | null;
  user?: ContextOverrideConfig | null;
  agent?: ContextOverrideConfig | null;
  effective: ContextEffectiveConfig;
  sources: Partial<Record<ContextOverrideKey, ContextConfigSource>>;
  inheritance?: ContextInheritanceMap | null;
  owner_id?: string | null;
  key_prefix?: string | null;
  user_id?: string | null;
  agent_id?: string | null;
}

export interface ContextUserConfigResponse {
  user_id: string;
  email?: string | null;
  context_config: ContextOverrideConfig | null;
  effective?: ContextEffectiveConfig;
  sources?: Partial<Record<ContextOverrideKey, ContextConfigSource>>;
  updated_at?: string | null;
}

export interface ContextAgentProfile {
  id: string;
  owner_id: string;
  user_id?: string | null;
  agent_name: string;
  context_config: ContextOverrideConfig | null;
  is_active: boolean;
  project_name?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ContextAgentProfilesResponse {
  agents: ContextAgentProfile[];
  count?: number;
}

export interface ContextAgentProfileCreateBody {
  owner_id: string;
  user_id?: string | null;
  agent_name: string;
  context_config: ContextOverrideConfig;
  is_active?: boolean;
}

export interface ContextAgentProfileUpdateBody {
  user_id?: string | null;
  agent_name?: string;
  context_config?: ContextOverrideConfig | null;
  is_active?: boolean;
}

export interface ContextMetrics {
  requests_observed: number;
  compactions_total: number;
  tool_clears_total: number;
  forks_total: number;
  tokens_saved_total: number;
  by_strategy: Record<string, { count: number; tokens_saved: number }>;
  avg_prefix_cache_hit_ratio: number | null;
}

export interface ContextMetricsResponse {
  mode: ContextMode;
  valid_modes: ContextMode[];
  config: ContextConfig;
  metrics: ContextMetrics;
}

export interface ContextSessionRow {
  owner_id: string;
  project_name?: string | null;
  owner_type?: string | null;
  api_key_prefix?: string | null;
  session_id: string;
  model: string;
  max_context_tokens: number | null;
  current_tokens: number;
  epoch: number;
  memory_version: number;
  compaction_count: number;
  tokens_saved_total: number;
  active_task: string | null;
  last_compaction_at: string | null;
  updated_at: string | null;
}

export interface ContextEventRow {
  id: number;
  epoch: number;
  strategy: string;
  tokens_before: number;
  tokens_after: number;
  items_affected: number;
  cache_hit_tokens: number | null;
  duration_ms: number;
  detail: string | null;
  created_at: string | null;
}

export interface ContextSessionDetail {
  session: ContextSessionRow & {
    summary_json?: Record<string, unknown> | null;
    prefix_hash?: string | null;
  };
  events: ContextEventRow[];
}

export interface ContextRetrieveHit {
  ref_id: string;
  score: number;
  kind: string;
  tool_name: string | null;
  paths: string[];
  captured_at: string | null;
  repo_rev: string | null;
  snippet: string;
  token_estimate: number;
}

export interface ContextRetrieveResponse {
  mode: "ref" | "hybrid";
  blob?: {
    ref_id: string;
    tool_name?: string | null;
    byte_size: number;
    content: string;
  };
  results?: ContextRetrieveHit[];
}

export const contextMetricsQuery = queryOptions({
  queryKey: ["context", "metrics"],
  queryFn: () => api<ContextMetricsResponse>("/admin/context/metrics"),
  refetchInterval: 10_000,
});

export const contextSessionsQuery = (ownerId = "") =>
  queryOptions({
    queryKey: ["context", "sessions", ownerId],
    queryFn: () => {
      const qs = ownerId.trim()
        ? `?owner_id=${encodeURIComponent(ownerId.trim())}&limit=100`
        : "?limit=100";
      return api<{ sessions: ContextSessionRow[]; count: number }>(`/admin/context/sessions${qs}`);
    },
    refetchInterval: 10_000,
  });

export const contextSessionDetailQuery = (sessionId: string, ownerId: string) =>
  queryOptions({
    queryKey: ["context", "session", ownerId, sessionId],
    queryFn: () =>
      api<ContextSessionDetail>(
        `/admin/context/sessions/${encodeURIComponent(sessionId)}?owner_id=${encodeURIComponent(ownerId)}`,
      ),
  });

export function updateContextSettings(body: Partial<ContextConfig> & { mode?: ContextMode }) {
  return api<{ mode: ContextMode; updated: boolean }>("/admin/context/settings", {
    method: "PUT",
    body,
  });
}

export function retrieveSessionContext(
  sessionId: string,
  body: { owner_id: string; query?: string; ref_id?: string; top_k?: number },
) {
  return api<ContextRetrieveResponse>(
    `/admin/context/sessions/${encodeURIComponent(sessionId)}/retrieve`,
    { method: "POST", body },
  );
}

export function deleteContextSession(sessionId: string, ownerId: string) {
  return api<{ session_id: string; owner_id: string; redis_deleted: number; db_deleted: number }>(
    `/admin/context/sessions/${encodeURIComponent(sessionId)}?owner_id=${encodeURIComponent(ownerId)}`,
    { method: "DELETE" },
  );
}

export const projectContextConfigQuery = (ownerId: string) =>
  queryOptions({
    queryKey: ["context", "project-config", ownerId],
    queryFn: () =>
      api<ContextEffectiveResponse>(
        `/admin/context/projects/${encodeURIComponent(ownerId)}/config`,
      ),
  });

export function updateProjectContextConfig(ownerId: string, config: ContextOverrideConfig | null) {
  return api<ContextEffectiveResponse>(
    `/admin/context/projects/${encodeURIComponent(ownerId)}/config`,
    { method: "PUT", body: { config } },
  );
}

export const keyContextConfigQuery = (prefix: string) =>
  queryOptions({
    queryKey: ["context", "key-config", prefix],
    queryFn: () =>
      api<ContextEffectiveResponse>(`/admin/context/keys/${encodeURIComponent(prefix)}/config`),
  });

export function updateKeyContextConfig(prefix: string, config: ContextOverrideConfig | null) {
  return api<ContextEffectiveResponse>(`/admin/context/keys/${encodeURIComponent(prefix)}/config`, {
    method: "PUT",
    body: { config },
  });
}

export const contextOverridesQuery = queryOptions({
  queryKey: ["context", "overrides"],
  queryFn: () => api<ContextOverridesResponse>("/admin/context/overrides"),
});

export const effectiveContextPolicyQuery = (params: ContextEffectivePolicyParams) => {
  const qs = new URLSearchParams();
  if (params.owner_id?.trim()) qs.set("owner_id", params.owner_id.trim());
  if (params.key_prefix?.trim()) qs.set("key_prefix", params.key_prefix.trim());
  if (params.user_id?.trim()) qs.set("user_id", params.user_id.trim());
  if (params.agent_id?.trim()) qs.set("agent_id", params.agent_id.trim());
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return queryOptions({
    queryKey: [
      "context",
      "effective",
      params.owner_id?.trim() ?? "",
      params.key_prefix?.trim() ?? "",
      params.user_id?.trim() ?? "",
      params.agent_id?.trim() ?? "",
    ],
    queryFn: () => api<ContextEffectivePolicyResponse>(`/admin/context/effective${suffix}`),
  });
};

export const userContextConfigQuery = (userId: string) =>
  queryOptions({
    queryKey: ["context", "user-config", userId.trim()],
    queryFn: () =>
      api<ContextUserConfigResponse>(`/admin/context/users/${encodeURIComponent(userId.trim())}`),
  });

export function updateUserContextConfig(
  userId: string,
  context_config: ContextOverrideConfig | null,
) {
  return api<ContextUserConfigResponse>(
    `/admin/context/users/${encodeURIComponent(userId.trim())}`,
    {
      method: "PUT",
      body: { context_config },
    },
  );
}

export const agentProfilesQuery = (ownerId = "") =>
  queryOptions({
    queryKey: ["context", "agents", ownerId.trim()],
    queryFn: async (): Promise<ContextAgentProfilesResponse> => {
      const qs = ownerId.trim() ? `?owner_id=${encodeURIComponent(ownerId.trim())}` : "";
      const res = await api<ContextAgentProfilesResponse | ContextAgentProfile[]>(
        `/admin/context/agents${qs}`,
      );
      if (Array.isArray(res)) {
        return { agents: res, count: res.length };
      }
      return { agents: res.agents ?? [], count: res.count ?? res.agents?.length ?? 0 };
    },
  });

export function createAgentProfile(body: ContextAgentProfileCreateBody) {
  return api<ContextAgentProfile>("/admin/context/agents", {
    method: "POST",
    body: { ...body },
  });
}

export function updateAgentProfile(id: string, body: ContextAgentProfileUpdateBody) {
  return api<ContextAgentProfile>(`/admin/context/agents/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: { ...body },
  });
}

export function deleteAgentProfile(id: string) {
  return api<{ deleted?: boolean; id?: string }>(
    `/admin/context/agents/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}
