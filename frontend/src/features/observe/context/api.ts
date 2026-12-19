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
