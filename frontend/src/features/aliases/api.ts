import { queryOptions } from "@tanstack/react-query";
import type { ModelServer } from "@/features/servers/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";

export interface ModelAlias {
  alias: string;
  backend_name: string;
  model_name: string;
  fallback_chain_id: number | null;
  created_at: string;
}

export interface ChainTarget {
  backend_name: string;
  model: string;
  translate: boolean;
}

export interface FallbackChain {
  id: number;
  name: string;
  targets: ChainTarget[];
  created_at: string;
}

export type OptimizerPreset =
  | "balanced"
  | "cost_first"
  | "latency_first"
  | "quality_first"
  | "custom";

export interface OptimizerWeights {
  w_cost: number;
  w_latency: number;
  w_quality: number;
  w_capacity: number;
}

export interface ModelMetadata {
  quality_tier: number;
  max_context_tokens: number | null;
  supports_tools: boolean;
  supports_vision: boolean;
}

export interface ProjectOptimizerOverride {
  enabled?: boolean | null;
  preset?: OptimizerPreset | null;
  weights?: OptimizerWeights | null;
  allowed_models?: string[] | null;
  excluded_models?: string[] | null;
  max_cost_per_request_usd?: number | null;
  budget_ceiling_steering?: boolean | null;
  model_metadata?: Record<string, ModelMetadata>;
}

export interface OptimizerPolicy {
  enabled: boolean;
  preset: OptimizerPreset;
  weights: OptimizerWeights;
  effective_weights: OptimizerWeights;
  presets: Record<string, OptimizerWeights>;
  budget_ceiling_steering: boolean;
  max_cost_per_request_usd: number | null;
  allowed_models: string[] | null;
  excluded_models: string[];
  model_metadata: Record<string, ModelMetadata>;
  project_overrides: Record<string, ProjectOptimizerOverride>;
}

export interface OptimizerPolicyUpdate {
  enabled?: boolean;
  preset?: OptimizerPreset;
  weights?: OptimizerWeights;
  budget_ceiling_steering?: boolean;
  max_cost_per_request_usd?: number | null;
  allowed_models?: string[] | null;
  excluded_models?: string[];
  model_metadata?: Record<string, ModelMetadata>;
}

export interface OptimizerSimulateRequest {
  body?: Record<string, unknown>;
  messages?: { role: string; content: unknown }[];
  model?: string;
  tools?: Record<string, unknown>[];
  max_tokens?: number;
  owner_id?: string;
  preset?: OptimizerPreset;
  weights?: OptimizerWeights;
  remaining_budget_usd?: number;
  restrict_to_requested_model?: boolean;
}

export interface OptimizerCandidateScores {
  cost: number;
  latency: number;
  quality: number;
  capacity: number;
}

export interface OptimizerCandidate {
  backend: string;
  model: string;
  excluded: boolean;
  exclusion_reason: string | null;
  estimated_cost_usd: number | null;
  avg_latency_s: number | null;
  kv_cache_pct: number | null;
  queue_depth: number;
  quality_tier: number;
  max_context_tokens: number | null;
  supports_tools: boolean;
  supports_vision: boolean;
  scores: OptimizerCandidateScores;
  total_score: number;
}

export interface OptimizerSimulateResponse {
  selected: {
    backend: string;
    model: string;
    total_score: number;
    scores: OptimizerCandidateScores;
    estimated_cost_usd: number | null;
    header: string;
  } | null;
  preset: string;
  weights: OptimizerWeights;
  complexity_tier: string;
  estimated_prompt_tokens: number;
  requires_tools: boolean;
  requires_vision: boolean;
  remaining_budget_usd: number | null;
  reason: string;
  candidates: OptimizerCandidate[];
  excluded: OptimizerCandidate[];
}

export const aliasKeys = {
  aliases: ["aliases", "list"] as const,
  chains: ["aliases", "chains"] as const,
  servers: ["servers", "list"] as const,
  optimizerPolicy: ["aliases", "optimizer", "policy"] as const,
};

export const aliasesQuery = queryOptions({
  queryKey: aliasKeys.aliases,
  queryFn: () => api<ModelAlias[]>("/admin/aliases"),
});

export const chainsQuery = queryOptions({
  queryKey: aliasKeys.chains,
  queryFn: () => api<FallbackChain[]>("/admin/fallback-chains"),
});

/** The server picker reads the same list as the Model servers page. */
export const serverOptionsQuery = queryOptions({
  queryKey: aliasKeys.servers,
  queryFn: () => api<ModelServer[]>("/admin/servers?limit=500"),
});

export const optimizerPolicyQuery = queryOptions({
  queryKey: aliasKeys.optimizerPolicy,
  queryFn: () => api<OptimizerPolicy>("/admin/optimizer/policy"),
});

export function useUpdateOptimizerPolicy() {
  return useApiMutation<OptimizerPolicyUpdate, OptimizerPolicy>(
    (payload) =>
      api<OptimizerPolicy>("/admin/optimizer/policy", {
        method: "PUT",
        body: payload as unknown as Record<string, unknown>,
      }),
    {
      success: "Optimizer policy saved",
      invalidate: [aliasKeys.optimizerPolicy],
    },
  );
}

export function useSimulateOptimizer() {
  return useApiMutation<OptimizerSimulateRequest, OptimizerSimulateResponse>((payload) =>
    api<OptimizerSimulateResponse>("/admin/optimizer/simulate", {
      method: "POST",
      body: payload as unknown as Record<string, unknown>,
    }),
  );
}
