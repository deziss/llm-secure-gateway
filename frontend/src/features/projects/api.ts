import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

/** "user" is shown as Personal, "project" as Team (legacy owners.js). */
export type OwnerType = "user" | "project";

export interface Owner {
  id: string;
  type: OwnerType;
  name: string;
  email: string | null;
  description: string | null;
  block_endpoints: boolean;
  is_active: boolean;
  max_keys: number;
  monthly_budget_usd?: number | null;
  /** Project-wide limits: null = the gateway default, 0 = unlimited. */
  rate_limit_rpm?: number | null;
  rate_limit_tpm?: number | null;
  max_concurrency?: number | null;
  created_at: string;
  updated_at: string | null;
  /** Not in the current OwnerResponse; read it only if the API starts returning it. */
  user_id?: string | null;
}

export interface ApiKey {
  prefix: string;
  owner_id: string;
  scopes: string[];
  expires_at: string | null;
  created_at: string;
  is_active: boolean;
  rate_limit_rpm: number | null;
  rate_limit_tpm: number | null;
  max_concurrency: number | null;
  monthly_budget_usd: number | null;
  rotated_from: string | null;
  rotated_at: string | null;
  rotation_grace_days: number;
  rotate_interval_days: number | null;
}

/** Returned once by POST /admin/keys and POST /admin/keys/{prefix}/rotate. */
export interface IssuedKey {
  api_key: string;
  prefix: string;
  owner_id: string;
  scopes: string[];
  created_at: string;
  expires_at: string | null;
}

export interface OwnerPermission {
  id: number;
  owner_id: string;
  backend_name: string;
  allowed_models: string[];
  created_at: string;
}

export type PermissionRequestStatus = "pending" | "approved" | "rejected" | "revoked";

export interface PermissionRequest {
  id: number;
  owner_id: string;
  backend_name: string;
  requested_models: string[];
  comment: string | null;
  status: PermissionRequestStatus;
  requested_by: string;
  requested_by_email: string | null;
  reviewed_by: string | null;
  reviewed_by_email: string | null;
  review_comment: string | null;
  created_at: string;
  reviewed_at: string | null;
}

export interface BackendName {
  name: string;
}

/**
 * Rate-limit fields shared by projects and keys. Sending a number sets that
 * limit, 0 means unlimited, and null clears it so the value is inherited —
 * a key from its project, a project from the gateway default
 * (Settings › Limits). Omitting the key leaves the stored value alone.
 */
export interface LimitsFields {
  rate_limit_rpm?: number | null;
  rate_limit_tpm?: number | null;
  max_concurrency?: number | null;
}

export interface ProjectBody extends LimitsFields {
  id?: string;
  name: string;
  email: string | null;
  type: OwnerType;
  description: string | null;
  max_keys: number;
  block_endpoints: boolean;
  monthly_budget_usd?: number | null;
  is_active?: boolean;
}

export interface KeyCreateBody extends LimitsFields {
  owner: string;
  scopes: string[];
  monthly_budget_usd?: number | null;
}

/** Edit an existing key's limits or budget. Only the fields you send change. */
export interface KeyUpdateBody extends LimitsFields {
  monthly_budget_usd?: number | null;
}

export interface Snippets {
  claude_code?: string;
  cursor?: string;
  continue_dev?: string;
  python_openai?: string;
  python_anthropic?: string;
  curl_openai?: string;
  curl_anthropic?: string;
}

const enc = encodeURIComponent;

export const ownersQuery = queryOptions({
  queryKey: ["projects", "owners"],
  queryFn: () => api<Owner[]>("/admin/projects?limit=500"),
});

export const ownerKeysQuery = (ownerId: string) =>
  queryOptions({
    queryKey: ["projects", "keys", ownerId],
    queryFn: () => api<ApiKey[]>(`/admin/projects/${enc(ownerId)}/keys?limit=500`),
  });

export const ownerPermissionsQuery = (ownerId: string) =>
  queryOptions({
    queryKey: ["projects", "permissions", ownerId],
    queryFn: () => api<OwnerPermission[]>(`/admin/projects/${enc(ownerId)}/permissions?limit=500`),
  });

export const backendNamesQuery = queryOptions({
  queryKey: ["projects", "backends"],
  queryFn: () => api<BackendName[]>("/admin/servers?limit=100"),
});

/** Managers and admins only: the Users list is refused to developers. */
export const userEmailsQuery = queryOptions({
  queryKey: ["projects", "user-emails"],
  queryFn: () => api<{ id: string; email: string }[]>("/admin/users?limit=1000"),
});

/** Admin only; the expiry note in the issue dialog is skipped for everyone else. */
export const keyExpiryDaysQuery = queryOptions({
  queryKey: ["projects", "key-expiry-days"],
  queryFn: async () => {
    const rows = await api<{ key: string; value: string }[]>("/admin/settings");
    const v = rows.find((r) => r.key === "KEY_EXPIRY_DAYS")?.value;
    const n = Number.parseInt(v ?? "0", 10);
    return Number.isFinite(n) && n > 0 ? n : 0;
  },
  retry: false,
});

/** Stands in for the API key in the snippets request; a real key in a URL ends up in access logs. */
const KEY_SENTINEL = "__LLM_GATEWAY_KEY__";

/** Puts the key into snippets built with the stand-in. Runs in the browser only. */
export const fillSnippetKey = (snippets: Snippets, key: string): Snippets =>
  Object.fromEntries(
    Object.entries(snippets).map(([k, v]) => [
      k,
      typeof v === "string" ? v.replaceAll(KEY_SENTINEL, () => key || "YOUR_API_KEY") : v,
    ]),
  ) as unknown as Snippets;

export const snippetsQuery = (model: string) =>
  queryOptions({
    queryKey: ["projects", "snippets", model],
    queryFn: () => {
      const params = new URLSearchParams({ key: KEY_SENTINEL });
      if (model) params.set("model", model);
      return api<Snippets>(`/api/client-snippets?${params.toString()}`);
    },
    staleTime: 60_000,
  });

export const createProject = (body: ProjectBody) =>
  api<Owner>("/admin/projects", {
    method: "POST",
    body: body as unknown as Record<string, unknown>,
  });

export const updateProject = (id: string, body: Partial<ProjectBody>) =>
  api<Owner>(`/admin/projects/${enc(id)}`, {
    method: "PATCH",
    body: body as unknown as Record<string, unknown>,
  });

export const deleteProject = (id: string) =>
  api(`/admin/projects/${enc(id)}`, { method: "DELETE" });

export const issueKey = (body: KeyCreateBody) =>
  api<IssuedKey>("/admin/keys", {
    method: "POST",
    body: body as unknown as Record<string, unknown>,
  });

export const updateKey = (prefix: string, body: KeyUpdateBody) =>
  api<ApiKey>(`/admin/keys/${enc(prefix)}`, {
    method: "PATCH",
    body: body as unknown as Record<string, unknown>,
  });

export const revokeKey = (prefix: string) =>
  api(`/admin/keys/${enc(prefix)}`, { method: "DELETE" });

export const rotateKey = (prefix: string, graceDays?: number) =>
  api<IssuedKey>(`/admin/keys/${enc(prefix)}/rotate`, {
    method: "POST",
    body: graceDays === undefined ? {} : { grace_days: graceDays },
  });

export const addPermission = (ownerId: string, backend: string, models: string[]) =>
  api<OwnerPermission>(`/admin/projects/${enc(ownerId)}/permissions`, {
    method: "POST",
    body: { backend_name: backend, allowed_models: models, allowed_endpoints: ["*"] },
  });

export const removePermission = (ownerId: string, permissionId: number) =>
  api(`/admin/projects/${enc(ownerId)}/permissions/${permissionId}`, { method: "DELETE" });

export const ownerPermissionRequestsQuery = (ownerId: string) =>
  queryOptions({
    queryKey: ["projects", "permission-requests", ownerId],
    queryFn: () =>
      api<PermissionRequest[]>(`/admin/projects/${enc(ownerId)}/permission-requests?limit=200`),
  });

export const allPermissionRequestsQuery = (status?: PermissionRequestStatus | "") =>
  queryOptions({
    queryKey: ["projects", "permission-requests", "all", status || "all"],
    queryFn: () => {
      const qs = new URLSearchParams({ limit: "200" });
      if (status) qs.set("status", status);
      return api<PermissionRequest[]>(`/admin/permission-requests?${qs.toString()}`);
    },
  });

export const createPermissionRequest = (
  ownerId: string,
  backend: string,
  models: string[],
  comment?: string,
) =>
  api<PermissionRequest>(`/admin/projects/${enc(ownerId)}/permission-requests`, {
    method: "POST",
    body: {
      backend_name: backend,
      requested_models: models,
      comment: comment?.trim() || null,
    },
  });

export const approvePermissionRequest = (
  requestId: number,
  reviewComment?: string,
  allowedModels?: string[],
) =>
  api<PermissionRequest>(`/admin/permission-requests/${requestId}/approve`, {
    method: "POST",
    body: {
      review_comment: reviewComment?.trim() || null,
      ...(allowedModels ? { allowed_models: allowedModels } : {}),
    },
  });

export const rejectPermissionRequest = (requestId: number, reviewComment?: string) =>
  api<PermissionRequest>(`/admin/permission-requests/${requestId}/reject`, {
    method: "POST",
    body: { review_comment: reviewComment?.trim() || null },
  });

export const revokePermissionRequest = (requestId: number, reviewComment?: string) =>
  api<PermissionRequest>(`/admin/permission-requests/${requestId}/revoke`, {
    method: "POST",
    body: { review_comment: reviewComment?.trim() || null },
  });
