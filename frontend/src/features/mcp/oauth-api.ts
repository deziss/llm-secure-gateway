import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

/** MCP OAuth (2.6.0 M3): consent, client registry, grants ("connected apps"). */

export type ClientKind = "cimd" | "preregistered" | "dcr";

export interface ConsentClient {
  client_id: string;
  name: string;
  /** Host the client's metadata document (CIMD) or client_uri lives on. */
  domain: string;
  kind: ClientKind | string;
  /** An admin verified this client; otherwise the page warns. */
  trusted: boolean;
  client_uri: string | null;
  redirect_uri: string;
  redirect_host: string;
}

export interface ConsentDetails {
  client: ConsentClient;
  scopes: string[];
  resource: string;
  resource_path: string | null;
  projects: { id: string; name: string }[];
  previously_approved: boolean;
  user: { email: string };
}

export interface McpClient {
  client_id: string;
  kind: ClientKind | string;
  name: string;
  domain: string;
  redirect_uris: string[];
  grant_types: string[];
  token_endpoint_auth_method: string;
  confidential: boolean;
  trusted: boolean;
  disabled: boolean;
  metadata_fetched_at: string | null;
  created_by: string | null;
  created_at: string | null;
  active_grants: number;
  /** Only in the create response; shown once. */
  client_secret?: string | null;
}

export interface McpClientList {
  oauth_enabled: boolean;
  issuer: string | null;
  dcr_enabled: boolean;
  clients: McpClient[];
}

export interface McpGrant {
  id: string;
  user_id: string;
  user_email: string;
  client_id: string;
  client_name: string;
  client_domain: string;
  client_trusted: boolean;
  owner_id: string | null;
  owner_name: string | null;
  resource: string;
  resource_path: string;
  scopes: string[];
  created_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
  revoked_reason: string | null;
}

const enc = encodeURIComponent;

export const oauthKeys = {
  consent: (rid: string) => ["mcp", "consent", rid] as const,
  clients: ["mcp", "oauth-clients"] as const,
  grants: ["mcp", "oauth-grants"] as const,
  mine: ["mcp", "my-connections"] as const,
};

export const consentQuery = (rid: string) =>
  queryOptions({
    queryKey: oauthKeys.consent(rid),
    queryFn: () => api<ConsentDetails>(`/auth/mcp/consent?rid=${enc(rid)}`),
    // One authorization request; re-fetching only re-binds the consent cookie.
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });

export const decideConsent = (body: {
  rid: string;
  decision: "approve" | "deny";
  owner_id?: string | null;
}) => api<{ redirect_to: string }>("/auth/mcp/consent", { method: "POST", body });

export const clientsQuery = queryOptions({
  queryKey: oauthKeys.clients,
  queryFn: () => api<McpClientList>("/admin/mcp-clients"),
});

export const grantsQuery = queryOptions({
  queryKey: oauthKeys.grants,
  queryFn: () => api<McpGrant[]>("/admin/mcp-grants"),
});

export const myConnectionsQuery = queryOptions({
  queryKey: oauthKeys.mine,
  queryFn: () => api<McpGrant[]>("/admin/mcp/me/connections"),
});

export const createClient = (body: {
  name: string;
  redirect_uris: string[];
  confidential: boolean;
}) => api<McpClient>("/admin/mcp-clients", { method: "POST", body });
export const patchClient = (clientId: string, body: { trusted?: boolean; disabled?: boolean }) =>
  api<McpClient>(`/admin/mcp-clients/${enc(clientId)}`, { method: "PATCH", body });
export const deleteClient = (clientId: string) =>
  api(`/admin/mcp-clients/${enc(clientId)}`, { method: "DELETE" });
export const revokeGrant = (gid: string) =>
  api(`/admin/mcp-grants/${enc(gid)}`, { method: "DELETE" });
export const revokeMyConnection = (gid: string) =>
  api(`/admin/mcp/me/connections/${enc(gid)}`, { method: "DELETE" });

/** M4: the signed-in user's own accounts on oauth_user upstream servers. */
export interface UpstreamAccount {
  slug: string;
  name: string;
  description: string | null;
  /** Enabled and within the plan quota. */
  available: boolean;
  connected: boolean;
  connected_at: string | null;
  issuer: string | null;
  scopes: string[];
  expires_at: string | null;
  refreshable: boolean;
}

export const upstreamKeys = { mine: ["mcp", "my-upstream-accounts"] as const };

export const myUpstreamAccountsQuery = queryOptions({
  queryKey: upstreamKeys.mine,
  queryFn: () => api<UpstreamAccount[]>("/admin/mcp/me/upstream-accounts"),
});

/** CSRF-protected POST; the browser then goes to the returned upstream authorization URL. */
export const connectUpstream = (slug: string) =>
  api<{ authorize_url: string }>(`/auth/mcp/upstream/${enc(slug)}/connect`, { method: "POST" });
export const disconnectUpstream = (slug: string) =>
  api(`/admin/mcp/me/upstream-accounts/${enc(slug)}`, { method: "DELETE" });
