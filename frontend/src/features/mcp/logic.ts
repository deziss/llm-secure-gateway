import type { Health } from "@/components/ui/status";
import type {
  AuthMode,
  Effect,
  McpOAuthSettings,
  McpServer,
  McpTransport,
  ToolDefinition,
} from "./api";

export type FormErrors = Record<string, string>;

export interface ServerValues {
  slug: string;
  name: string;
  transport: McpTransport;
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
  /** stdio transport. */
  stdioCommand: string;
  stdioArgs: string;
  stdioCwd: string;
  stdioEnv: string;
  allowPrivate: boolean;
  defaultEffect: Effect;
  timeoutS: string;
  enabled: boolean;
}

export const SLUG_RE = /^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,31}$/;

export const TRANSPORTS: { value: McpTransport; label: string; shortLabel: string }[] = [
  { value: "streamable-http", label: "Streamable HTTP", shortLabel: "HTTP" },
  { value: "sse", label: "Legacy HTTP+SSE", shortLabel: "SSE" },
  { value: "stdio", label: "Local stdio subprocess", shortLabel: "stdio" },
];

export const knownTransport = (t: string): McpTransport =>
  TRANSPORTS.find((x) => x.value === t)?.value ?? "streamable-http";

export const transportLabel = (t: string): string =>
  TRANSPORTS.find((x) => x.value === t)?.shortLabel ?? t;

export function emptyServer(): ServerValues {
  return {
    slug: "",
    name: "",
    transport: "streamable-http",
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
    stdioCommand: "",
    stdioArgs: "",
    stdioCwd: "",
    stdioEnv: "",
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

export function parseStdioArgs(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed) return [];
  if (trimmed.includes("\n")) {
    return trimmed
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  }
  const args: string[] = [];
  let cur = "";
  let quote: '"' | "'" | null = null;
  let inToken = false;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (ch === undefined) continue;
    if (quote) {
      if (ch === "\\" && quote === '"' && i + 1 < trimmed.length) {
        cur += trimmed[++i];
      } else if (ch === quote) {
        quote = null;
      } else {
        cur += ch;
      }
      inToken = true;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      inToken = true;
    } else if (/\s/.test(ch)) {
      if (inToken) {
        args.push(cur);
        cur = "";
        inToken = false;
      }
    } else {
      cur += ch;
      inToken = true;
    }
  }
  if (inToken) args.push(cur);
  return args;
}

const hasControlChars = (s: string) => s.includes("\0") || s.includes("\r") || s.includes("\n");

export function parseStdioEnv(raw: string): { env: Record<string, string> | null; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { env: null };

  if (trimmed.startsWith("{")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      return { env: null, error: "Invalid JSON object for environment variables." };
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { env: null, error: "JSON environment variables must be an object." };
    }
    const env: Record<string, string> = {};
    for (const [k, val] of Object.entries(parsed as Record<string, unknown>)) {
      if (!k || k.includes("=") || hasControlChars(k)) {
        return { env: null, error: `Invalid environment variable name '${k}'.` };
      }
      if (typeof val !== "string" || val.includes("\0")) {
        return { env: null, error: `Environment variable '${k}' must have a string value.` };
      }
      env[k] = val;
    }
    return { env };
  }

  const env: Record<string, string> = {};
  for (const rawLine of trimmed.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) {
      return { env: null, error: `Expected KEY=VALUE on line '${line}'.` };
    }
    const key = line.slice(0, eq).trim();
    const val = line.slice(eq + 1);
    if (!key || hasControlChars(key)) {
      return { env: null, error: `Invalid environment variable name '${key}'.` };
    }
    if (val.includes("\0")) {
      return { env: null, error: `Invalid value for environment variable '${key}'.` };
    }
    env[key] = val;
  }
  return { env };
}

export function serverToValues(s: McpServer): ServerValues {
  const o = s.oauth ?? {};
  return {
    slug: s.slug,
    name: s.name,
    transport: knownTransport(s.transport),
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
    stdioCommand: s.stdio_command ?? "",
    stdioArgs: (s.stdio_args ?? []).join("\n"),
    stdioCwd: s.stdio_cwd ?? "",
    // Backend never returns stdio_env values; keep empty so existing secrets are never echoed.
    stdioEnv: "",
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
  if (v.transport === "stdio") {
    const cmd = v.stdioCommand.trim();
    if (!cmd) e.stdioCommand = "Enter the executable command or absolute path.";
    else if (hasControlChars(cmd)) e.stdioCommand = "Command contains invalid control characters.";
    if (hasControlChars(v.stdioCwd)) e.stdioCwd = "Working directory contains invalid characters.";
    const parsedEnv = parseStdioEnv(v.stdioEnv);
    if (parsedEnv.error) e.stdioEnv = parsedEnv.error;
  } else {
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
  }
  const t = Number(v.timeoutS);
  if (!Number.isFinite(t) || t < 1 || t > 300) e.timeoutS = "Between 1 and 300 seconds.";
  return e;
}

export function toServerPayload(v: ServerValues, opts: { editing: boolean }) {
  const body: Record<string, unknown> = {
    name: v.name.trim() || v.slug.trim(),
    transport: v.transport,
    description: v.description.trim() || null,
    default_effect: v.defaultEffect,
    timeout_s: Number(v.timeoutS),
    enabled: v.enabled,
  };
  if (!opts.editing) body.slug = v.slug.trim();
  if (v.transport === "stdio") {
    const url = v.url.trim();
    if (/^stdio:\/\/[^\s/]+/i.test(url)) body.url = url;
    body.stdio_command = v.stdioCommand.trim();
    body.stdio_args = parseStdioArgs(v.stdioArgs);
    body.stdio_cwd = v.stdioCwd.trim() || null;
    // Omit stdio_env when blank so editing never wipes or echoes stored secrets.
    const { env } = parseStdioEnv(v.stdioEnv);
    if (env) body.stdio_env = env;
    return body;
  }
  body.url = v.url.trim();
  body.auth_mode = v.authMode;
  body.allow_private = v.allowPrivate;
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
