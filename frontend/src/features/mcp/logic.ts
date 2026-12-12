import type { Health } from "@/components/ui/status";
import type { AuthMode, Effect, McpOAuthSettings, McpServer, ToolDefinition } from "./api";

export type FormErrors = Record<string, string>;

export interface ServerValues {
  slug: string;
  name: string;
  url: string;
  description: string;
  authMode: AuthMode;
  headerName: string;
  secret: string;
  /** OAuth modes (client_credentials, oauth_user, token_exchange). */
  clientId: string;
  authorizationServer: string;
  tokenEndpoint: string;
  authorizationEndpoint: string;
  scope: string;
  audience: string;
  clientRegistration: NonNullable<McpOAuthSettings["client_registration"]>;
  allowPrivate: boolean;
  defaultEffect: Effect;
  timeoutS: string;
  enabled: boolean;
}

export const SLUG_RE = /^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,31}$/;

export function emptyServer(): ServerValues {
  return {
    slug: "",
    name: "",
    url: "",
    description: "",
    authMode: "none",
    headerName: "Authorization",
    secret: "",
    clientId: "",
    authorizationServer: "",
    tokenEndpoint: "",
    authorizationEndpoint: "",
    scope: "",
    audience: "",
    clientRegistration: "auto",
    allowPrivate: false,
    defaultEffect: "deny",
    timeoutS: "30",
    enabled: true,
  };
}

export const AUTH_MODES: { value: AuthMode; label: string }[] = [
  { value: "none", label: "None" },
  { value: "static", label: "Static header" },
  { value: "client_credentials", label: "OAuth client credentials" },
  { value: "oauth_user", label: "OAuth, each user's own account" },
  { value: "token_exchange", label: "OAuth token exchange (RFC 8693)" },
];

export const isOAuthMode = (m: AuthMode) =>
  m === "client_credentials" || m === "oauth_user" || m === "token_exchange";

const knownMode = (m: string): AuthMode =>
  (AUTH_MODES.find((x) => x.value === m)?.value ?? "none") as AuthMode;

export function serverToValues(s: McpServer): ServerValues {
  const o = s.oauth ?? {};
  return {
    slug: s.slug,
    name: s.name,
    url: s.url,
    description: s.description ?? "",
    authMode: knownMode(s.auth_mode),
    headerName: s.header_name ?? "Authorization",
    // Masked value: sent back unchanged means "keep the stored credential".
    secret: s.secret ?? "",
    clientId: o.client_id ?? "",
    authorizationServer: o.authorization_server ?? "",
    tokenEndpoint: o.token_endpoint ?? "",
    authorizationEndpoint: o.authorization_endpoint ?? "",
    scope: o.scope ?? "",
    audience: o.audience ?? "",
    clientRegistration: o.client_registration ?? "auto",
    allowPrivate: s.allow_private,
    defaultEffect: s.default_effect,
    timeoutS: String(s.timeout_s),
    enabled: s.enabled,
  };
}

export function validateServer(
  v: ServerValues,
  opts: { editing: boolean; hasSecret?: boolean },
): FormErrors {
  const e: FormErrors = {};
  if (!opts.editing && !SLUG_RE.test(v.slug.trim()))
    e.slug = "Use 1-32 lowercase letters, digits and single hyphens.";
  const url = v.url.trim();
  if (!/^https?:\/\/[^\s/]+/i.test(url)) e.url = "Enter the server's MCP endpoint URL.";
  else if (url.startsWith("http://") && !v.allowPrivate)
    e.url = "Plain http is only allowed for private servers; use https.";
  if (v.authMode === "static") {
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}$/.test(v.headerName.trim()))
      e.headerName = "Enter a header name such as Authorization.";
    if (!v.secret.trim() && !opts.hasSecret)
      e.secret = "Enter the value the gateway sends upstream.";
  }
  if (isOAuthMode(v.authMode)) {
    for (const [k, val] of [
      ["authorizationServer", v.authorizationServer],
      ["tokenEndpoint", v.tokenEndpoint],
      ["authorizationEndpoint", v.authorizationEndpoint],
    ] as const) {
      if (val.trim() && !/^https?:\/\/[^\s/]+/i.test(val.trim())) e[k] = "Enter an https URL.";
    }
    if (v.authMode === "client_credentials" && !v.clientId.trim())
      e.clientId = "The client ID the upstream issued to the gateway.";
    if (
      v.authMode === "oauth_user" &&
      v.clientRegistration === "preregistered" &&
      !v.clientId.trim()
    )
      e.clientId = "Enter the client ID the upstream registered for the gateway.";
    if (v.authorizationEndpoint.trim() && !v.tokenEndpoint.trim())
      e.tokenEndpoint = "An authorization endpoint override needs the token endpoint too.";
  }
  const t = Number(v.timeoutS);
  if (!Number.isFinite(t) || t < 1 || t > 300) e.timeoutS = "Between 1 and 300 seconds.";
  return e;
}

export function toServerPayload(v: ServerValues, opts: { editing: boolean }) {
  const body: Record<string, unknown> = {
    name: v.name.trim() || v.slug.trim(),
    url: v.url.trim(),
    description: v.description.trim() || null,
    auth_mode: v.authMode,
    allow_private: v.allowPrivate,
    default_effect: v.defaultEffect,
    timeout_s: Number(v.timeoutS),
    enabled: v.enabled,
  };
  if (!opts.editing) body.slug = v.slug.trim();
  if (v.authMode === "static") {
    body.header_name = v.headerName.trim();
    if (v.secret.trim()) body.secret = v.secret.trim();
  }
  if (isOAuthMode(v.authMode)) {
    const oauth: McpOAuthSettings = {};
    const put = (k: keyof McpOAuthSettings, val: string) => {
      if (val.trim()) (oauth as Record<string, string>)[k] = val.trim();
    };
    put("client_id", v.clientId);
    put("authorization_server", v.authorizationServer);
    put("token_endpoint", v.tokenEndpoint);
    put("authorization_endpoint", v.authorizationEndpoint);
    put("scope", v.scope);
    put("audience", v.audience);
    if (v.authMode === "oauth_user") oauth.client_registration = v.clientRegistration;
    body.oauth = oauth;
    if (v.clientId.trim() && v.secret.trim()) body.secret = v.secret.trim();
  }
  return body;
}

export function serverHealth(s: McpServer): { health: Health; label: string } {
  if (!s.enabled) return { health: "idle", label: "Disabled" };
  if (s.active === false) return { health: "warn", label: "Over quota" };
  if (s.status === "ok") return { health: "ok", label: "Healthy" };
  if (s.status === "error") return { health: "down", label: "Error" };
  return { health: "unknown", label: "Not checked" };
}

/** Quota banner text, or null when unlimited and nothing to say. */
export function quotaMessage(limit: number | null | undefined, count: number): string | null {
  if (limit == null) return null;
  if (count > limit)
    return `${count} servers registered, ${limit} allowed on this plan: only the oldest ${limit} are active.`;
  if (count >= limit) return `${count} of ${limit} MCP servers used. Upgrade to register more.`;
  return `${count} of ${limit} MCP servers used on this plan.`;
}

export interface DefinitionChange {
  field: string;
  before: string;
  after: string;
}

const show = (v: unknown) => (v === undefined ? "(none)" : JSON.stringify(v, null, 2));

/** Field-level diff between the approved and the current tool definition. */
export function definitionChanges(
  approved: ToolDefinition | null,
  current: ToolDefinition,
): DefinitionChange[] {
  const fields = ["title", "description", "inputSchema", "outputSchema", "annotations"] as const;
  const out: DefinitionChange[] = [];
  for (const f of fields) {
    const before = show(approved?.[f]);
    const after = show(current[f]);
    if (before !== after) out.push({ field: f, before, after });
  }
  return out;
}

export interface PermissionValues {
  subjectType: "owner" | "key";
  subject: string;
  server: string;
  tool: string;
  effect: Effect;
}

export function validatePermission(v: PermissionValues): FormErrors {
  const e: FormErrors = {};
  if (!v.subject.trim())
    e.subject = v.subjectType === "key" ? "Choose a key." : "Choose a project.";
  const tool = v.tool.trim();
  if (!tool) e.tool = "Enter a tool name, a prefix ending in *, or *.";
  else if (tool !== "*" && !/^[A-Za-z0-9_\-./]{1,127}\*?$/.test(tool))
    e.tool = "Letters, digits, _ - . / only, optionally ending in *.";
  return e;
}

export function toPermissionPayload(v: PermissionValues) {
  return {
    subject_type: v.subjectType,
    subject: v.subject.trim(),
    server: v.server || null,
    tool: v.tool.trim(),
    effect: v.effect,
  };
}

/** Client config snippets shown on the page. */
export function clientConfig(origin: string, slug?: string) {
  const url = `${origin}/mcp${slug ? `/${slug}` : ""}`;
  return {
    url,
    claudeCode: `claude mcp add --transport http gateway ${url} --header "x-api-key: $GATEWAY_API_KEY"`,
  };
}
