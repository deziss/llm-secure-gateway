import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type ThrottleMode = "off" | "observe" | "queue" | "throttle_and_fallback";

export interface ThrottleConfig {
  mode: ThrottleMode;
  soft_kv_pct: number;
  hard_kv_pct: number;
  soft_vram_pct: number;
  hard_vram_pct: number;
  soft_util_pct: number;
  hard_util_pct: number;
  soft_temp_c: number;
  hard_temp_c: number;
  soft_queue_depth: number;
  hard_queue_depth: number;
  min_concurrency: number;
  max_concurrency: number;
  gradient_shrink: number;
  queue_max_depth: number;
  queue_timeout_s: number;
  queue_aging_s: number;
  forecast_enabled: boolean;
  forecast_horizon_s: number;
  seasonal_weight: number;
  allow_model_fallback: boolean;
  fallback_chain_id: number | null;
  priority: number;
  max_simultaneous: number;
  max_queued: number;
}

export type ThrottleConfigKey = keyof ThrottleConfig;

export type ThrottleOverrideConfig = Partial<
  Record<ThrottleConfigKey, string | number | boolean | null>
>;

export type ThrottleConfigSource = "global" | "project";

export interface ThrottleSettingsResponse {
  mode: ThrottleMode;
  valid_modes?: ThrottleMode[];
  config: Partial<ThrottleConfig>;
}

export interface ThrottleEffectiveResponse {
  global: Partial<ThrottleConfig>;
  project: ThrottleOverrideConfig | null;
  effective: Partial<ThrottleConfig>;
  sources?: Partial<Record<ThrottleConfigKey, ThrottleConfigSource>>;
  owner_id: string;
  project_name?: string | null;
}

export interface ThrottleForecastResponse {
  horizon_s?: number;
  pressure_score?: number | null;
  kv_cache_pct?: number | null;
  vram_pct?: number | null;
  util_pct?: number | null;
  temp_c?: number | null;
  queue_depth?: number | null;
  seasonal_baseline?: number | null;
  seasonal_samples?: number | null;
  seasonal_note?: string | null;
  confidence?: number | null;
  generated_at?: string | null;
}

export interface ThrottleTargetStatus {
  backend: string;
  model: string;
  adaptive_limit: number;
  min_concurrency?: number;
  max_concurrency?: number;
  inflight: number;
  queued: number;
  pressure_score: number;
  kv_cache_pct?: number | null;
  vram_pct?: number | null;
  util_pct?: number | null;
  temp_c?: number | null;
  queue_depth?: number | null;
  forecast?: ThrottleForecastResponse | null;
  throttled?: boolean;
  reason?: string | null;
}

export interface ThrottleStatusResponse {
  mode: ThrottleMode;
  valid_modes?: ThrottleMode[];
  config?: Partial<ThrottleConfig>;
  targets: ThrottleTargetStatus[];
  total_inflight?: number;
  total_queued?: number;
  overall_pressure?: number | null;
  forecast?: ThrottleForecastResponse | null;
  seasonal_note?: string | null;
  updated_at?: string | null;
}

export const throttleStatusQuery = queryOptions({
  queryKey: ["throttle", "status"],
  queryFn: () => api<ThrottleStatusResponse>("/admin/throttle/status"),
  refetchInterval: 10_000,
});

export const throttleSettingsQuery = queryOptions({
  queryKey: ["throttle", "settings"],
  queryFn: () => api<ThrottleSettingsResponse>("/admin/throttle/settings"),
});

export function updateThrottleSettings(body: ThrottleOverrideConfig) {
  return api<ThrottleSettingsResponse>("/admin/throttle/settings", {
    method: "PUT",
    body: { config: body },
  });
}

export const projectThrottleConfigQuery = (ownerId: string) =>
  queryOptions({
    queryKey: ["throttle", "project-config", ownerId],
    queryFn: () =>
      api<ThrottleEffectiveResponse>(
        `/admin/throttle/projects/${encodeURIComponent(ownerId)}/config`,
      ),
  });

export function updateProjectThrottleConfig(
  ownerId: string,
  config: ThrottleOverrideConfig | null,
) {
  return api<ThrottleEffectiveResponse>(
    `/admin/throttle/projects/${encodeURIComponent(ownerId)}/config`,
    { method: "PUT", body: { config } },
  );
}
