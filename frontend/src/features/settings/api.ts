import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export interface SystemSetting {
  key: string;
  value: string;
  updated_at?: string | null;
}

export interface LicenseStatus {
  tier: string;
  is_valid: boolean;
  is_community: boolean;
  key_masked: string;
  hardware_id: string;
  last_error: string | null;
  last_error_code: string | null;
  lease_expires_at: string | null;
  grace_expires_at: string | null;
  last_validated_at: string | null;
  features: Record<string, boolean>;
  limits: Record<string, number>;
  effective_limits: { max_backends: number | null; max_keys: number | null };
  capabilities: Record<string, boolean>;
  capability_labels: Record<string, string>;
}

export interface Invite {
  code: string;
  created_by: string;
  used_by: string | null;
  is_used: boolean;
  created_at: string;
}

export interface Bot {
  id: number;
  name: string;
  platform: string;
  backend_name: string;
  model_name: string | null;
  system_prompt: string | null;
  enabled: boolean;
  history_limit: number;
  created_at: string;
  webhook_url?: string | null;
}

export const settingsKeys = {
  settings: ["settings"] as const,
  license: ["license"] as const,
  invites: ["invites"] as const,
  bots: ["bots"] as const,
};

/** Admin only. Managers never call it. */
export const settingsQuery = queryOptions({
  queryKey: settingsKeys.settings,
  queryFn: () => api<SystemSetting[]>("/admin/settings"),
});

export const licenseQuery = queryOptions({
  queryKey: settingsKeys.license,
  queryFn: () => api<LicenseStatus>("/admin/license/status"),
});

export const invitesQuery = queryOptions({
  queryKey: settingsKeys.invites,
  queryFn: () => api<Invite[]>("/admin/invites?limit=200"),
});

export const botsQuery = queryOptions({
  queryKey: settingsKeys.bots,
  queryFn: () => api<Bot[]>("/admin/bots?limit=200"),
});
