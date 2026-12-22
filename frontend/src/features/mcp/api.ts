import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type McpTransport = "streamable-http" | "sse" | "stdio";
export type AuthMode = "none" | "static" | "client_credentials" | "oauth_user" | "token_exchange";

/** Non-secret settings of the OAuth upstream modes (the client secret travels as `secret`). */
export interface McpOAuthSettings {
  /** Issuer of the upstream authorization server; empty = discover from the server's 401. */
  authorization_server?: string;
  /** Air-gapped overrides: skip discovery. */
  token_endpoint?: string;
  authorization_endpoint?: string;
  issuer?: string;
  scope?: string;
  audience?: string;
  resource?: string;
  client_id?: string;
  token_auth_method?: "client_secret_basic" | "client_secret_post" | "none";
  client_registration?: "auto" | "cimd" | "preregistered" | "dcr";
}
export type Effect = "allow" | "deny";
export type ToolState = "active" | "changed" | "disabled" | "removed";

export interface McpServer {
  id: number;
  slug: string;
  name: string;
  description: string | null;
  url: string;
  enabled: boolean;
  /** Enabled and within the license quota (the oldest N after a downgrade). */
  active: boolean | null;
  transport: McpTransport | string;
  auth_mode: AuthMode | string;
  header_name: string | null;
  has_secret: boolean;
  /** Masked; echoing it back means "unchanged". */
  secret: string | null;
  /** OAuth modes only. */
  oauth?: McpOAuthSettings | null;
  /** stdio transport only. */
  stdio_command?: string | null;
  stdio_args?: string[] | null;
  stdio_cwd?: string | null;
  stdio_env_keys?: string[];
  stdio_upstreams_enabled?: boolean;
  /** oauth_user / token_exchange: the upstream credential belongs to each user. */
  per_user?: boolean;
  allow_private: boolean;
  private_upstreams_enabled: boolean;
  default_effect: Effect;
  timeout_s: number;
  max_response_bytes: number;
  protocol_era: "modern" | "legacy" | null;
  protocol_version: string | null;
  server_info: { name?: string; version?: string; title?: string };
  status: "unknown" | "ok" | "error" | string;
  last_error: string | null;
  last_checked_at: string | null;
  tools_refreshed_at: string | null;
  tool_counts: Partial<Record<ToolState, number>>;
  endpoint: string;
  created_at: string | null;
  updated_at: string | null;
  refresh_error?: string | null;
}

export interface McpQuota {
  limit: number | null;
  count: number;
  active: number;
  tier: string;
}

export interface ToolDefinition {
  name?: string;
  title?: string;
  description?: string;
  inputSchema?: unknown;
  outputSchema?: unknown;
  annotations?: unknown;
}

export interface McpTool {
  name: string;
  title: string | null;
  description: string | null;
  state: ToolState;
  enabled: boolean;
  definition: ToolDefinition;
  approved_definition: ToolDefinition | null;
  def_hash: string;
  approved_hash: string | null;
  approved_by: string | null;
  approved_at: string | null;
  first_seen: string | null;
  last_seen: string | null;
  removed_at: string | null;
}

export interface McpPermission {
  id: number;
  subject_type: "key" | "owner";
  /** Key prefix or project id. */
  subject: string;
  owner_id: string | null;
  /** Server slug; null = every server. */
  server: string | null;
  tool: string;
  effect: Effect;
  created_by: string | null;
  created_at: string | null;
}

export interface TestResult {
  ok: boolean;
  era?: string;
  version?: string;
  server_info?: { name?: string; version?: string };
  latency_ms: number;
  error?: string;
}

const enc = encodeURIComponent;

export const mcpKeys = {
  servers: ["mcp", "servers"] as const,
  quota: ["mcp", "quota"] as const,
  tools: (slug: string) => ["mcp", "tools", slug] as const,
  permissions: ["mcp", "permissions"] as const,
};

export const serversQuery = queryOptions({
  queryKey: mcpKeys.servers,
  queryFn: () => api<McpServer[]>("/admin/mcp-servers"),
});

export const quotaQuery = queryOptions({
  queryKey: mcpKeys.quota,
  queryFn: () => api<McpQuota>("/admin/mcp-servers/quota"),
});

export const toolsQuery = (slug: string) =>
  queryOptions({
    queryKey: mcpKeys.tools(slug),
    queryFn: () => api<McpTool[]>(`/admin/mcp-servers/${enc(slug)}/tools`),
  });

export const permissionsQuery = queryOptions({
  queryKey: mcpKeys.permissions,
  queryFn: () => api<McpPermission[]>("/admin/mcp-permissions"),
});

export const createServer = (body: Record<string, unknown>) =>
  api<McpServer>("/admin/mcp-servers", { method: "POST", body });
export const updateServer = (slug: string, body: Record<string, unknown>) =>
  api<McpServer>(`/admin/mcp-servers/${enc(slug)}`, { method: "PATCH", body });
export const deleteServer = (slug: string) =>
  api(`/admin/mcp-servers/${enc(slug)}`, { method: "DELETE" });
export const testServer = (slug: string) =>
  api<TestResult>(`/admin/mcp-servers/${enc(slug)}/test`, { method: "POST" });
export const refreshTools = (slug: string) =>
  api<{ tools: Record<string, number> }>(`/admin/mcp-servers/${enc(slug)}/refresh-tools`, {
    method: "POST",
  });
export const patchTool = (
  slug: string,
  name: string,
  body: { enabled?: boolean; approve?: boolean },
) => api<McpTool>(`/admin/mcp-servers/${enc(slug)}/tools/${enc(name)}`, { method: "PATCH", body });
export const createPermission = (body: Record<string, unknown>) =>
  api<McpPermission>("/admin/mcp-permissions", { method: "POST", body });
export const deletePermission = (id: number) =>
  api(`/admin/mcp-permissions/${id}`, { method: "DELETE" });
