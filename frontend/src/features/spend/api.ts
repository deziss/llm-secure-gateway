import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export interface OwnerSpend {
  owner_id: string;
  total_cost: number;
  total_input_tokens: number;
  total_output_tokens: number;
  request_count: number;
}

export interface ModelSpend {
  model: string;
  provider: string;
  total_cost: number;
  request_count: number;
}

export interface ModelPricing {
  id: number;
  model: string;
  provider: string;
  input_cost_per_1m: number;
  output_cost_per_1m: number;
  cached_input_cost_per_1m: number | null;
  source: "manual" | "provider_catalog" | (string & {});
  description: string | null;
  created_at: string;
  updated_at: string | null;
}

export const spendKeys = {
  owners: ["spend", "owners"] as const,
  models: ["spend", "models"] as const,
  pricing: ["spend", "pricing"] as const,
};

export const ownerSpendQuery = queryOptions({
  queryKey: spendKeys.owners,
  queryFn: () => api<OwnerSpend[]>("/admin/spend/summary"),
});

export const modelSpendQuery = queryOptions({
  queryKey: spendKeys.models,
  queryFn: () => api<ModelSpend[]>("/admin/spend/by-model"),
});

export const pricingQuery = queryOptions({
  queryKey: spendKeys.pricing,
  queryFn: () => api<ModelPricing[]>("/admin/pricing"),
});
