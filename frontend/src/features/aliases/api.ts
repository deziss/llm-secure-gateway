import { queryOptions } from "@tanstack/react-query";
import type { ModelServer } from "@/features/servers/api";
import { api } from "@/lib/api";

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

export const aliasKeys = {
  aliases: ["aliases", "list"] as const,
  chains: ["aliases", "chains"] as const,
  servers: ["servers", "list"] as const,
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
