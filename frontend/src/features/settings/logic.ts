import type { Role, UIContext } from "@/features/session/api";
import { ROLE_RANK } from "@/features/session/api";

export const SETTINGS_TABS = [
  "general",
  "access",
  "sso",
  "routing",
  "caching",
  "compliance",
  "scope",
  "license",
  "bots",
] as const;
export type SettingsTab = (typeof SETTINGS_TABS)[number];

export const TAB_LABEL: Record<SettingsTab, string> = {
  general: "General",
  access: "Access",
  sso: "Single sign-on",
  routing: "Routing",
  caching: "Caching",
  compliance: "Compliance",
  scope: "Scope policy",
  license: "License",
  bots: "Bots",
};

/** Tabs that need an admin (legacy marks them with a dagger). */
export const ADMIN_TABS: ReadonlySet<SettingsTab> = new Set([
  "sso",
  "routing",
  "caching",
  "compliance",
  "scope",
  "license",
]);

export function visibleTabs(role: Role | undefined): SettingsTab[] {
  const isAdmin = role === "admin";
  const isManager = (ROLE_RANK[role ?? ""] ?? -1) >= (ROLE_RANK.manager ?? 2);
  return SETTINGS_TABS.filter((t) => {
    if (!isManager) return false;
    return ADMIN_TABS.has(t) ? isAdmin : true;
  });
}

export function isTabVisible(tab: SettingsTab, ctx: UIContext): boolean {
  return visibleTabs(ctx.user?.role).includes(tab);
}

/** Settings are stored as strings; booleans are "true" or "false". */
export const parseBool = (v: string | undefined | null) =>
  (v ?? "").trim().toLowerCase() === "true";

export const boolValue = (on: boolean) => (on ? "true" : "false");

/** Key auto-rotation in days: whole number from 0 to 365, anything else is 0. */
export function clampExpiryDays(raw: string | number): number {
  const n = typeof raw === "number" ? raw : Number.parseInt(raw, 10);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(365, Math.trunc(n)));
}

/** Empty clears the webhook. Otherwise it must be an http(s) URL. */
export function validateWebhookUrl(url: string): string | null {
  const v = url.trim();
  if (!v) return null;
  try {
    const u = new URL(v);
    return u.protocol === "http:" || u.protocol === "https:"
      ? null
      : "Use an http:// or https:// URL.";
  } catch {
    return "Enter a full URL, for example https://hooks.example.com/alerts.";
  }
}

export type ScopeRule = [prefix: string, scope: string];

/** Built-in defaults, same as policy.py DEFAULT_RULES and the legacy table. */
export const BUILTIN_RULES: ScopeRule[] = [
  ["/api/chat", "llm:chat"],
  ["/v1/chat/completions", "llm:chat"],
  ["/v1/completions", "llm:chat"],
  ["/api/generate", "llm:chat"],
  ["/api/embeddings", "llm:embed"],
  ["/v1/embeddings", "llm:embed"],
  ["/api/tags", "llm:read"],
  ["/v1/models", "llm:read"],
  ["/api/ps", "llm:read"],
];

/** SCOPE_RULES holds a JSON array of [prefix, scope] pairs. Anything malformed reads as no custom rules. */
export function parseScopeRules(raw: string | undefined | null): ScopeRule[] {
  if (!raw?.trim()) return [];
  try {
    const data: unknown = JSON.parse(raw);
    if (!Array.isArray(data)) return [];
    return data.filter(
      (r): r is ScopeRule =>
        Array.isArray(r) && r.length === 2 && typeof r[0] === "string" && typeof r[1] === "string",
    );
  } catch {
    return [];
  }
}

export function serializeScopeRules(rules: ScopeRule[]): string {
  return rules.length > 0 ? JSON.stringify(rules) : "";
}

export function validateScopeRule(
  prefix: string,
  scope: string,
): { prefix?: string; scope?: string } {
  const e: { prefix?: string; scope?: string } = {};
  if (!prefix.trim()) e.prefix = "Enter an endpoint prefix, for example /v1/custom.";
  else if (!prefix.trim().startsWith("/")) e.prefix = "The prefix must start with /.";
  if (!scope.trim()) e.scope = "Choose the scope a key needs for this prefix.";
  return e;
}

/** Quota label for the License tab: null means unlimited. */
export const quotaLabel = (n: number | null | undefined) => (n == null ? "Unlimited" : String(n));

export const TIER_LABEL: Record<string, string> = {
  community: "Community",
  pro: "Pro",
  enterprise: "Enterprise",
};

export const tierLabel = (tier: string) => TIER_LABEL[tier.toLowerCase()] ?? tier;

export const BOT_PLATFORMS = [
  { value: "telegram", label: "Telegram", enabled: true },
  { value: "discord", label: "Discord (not available yet)", enabled: false },
] as const;

export interface BotValues {
  name: string;
  platform: string;
  token: string;
  backendName: string;
  modelName: string;
  systemPrompt: string;
  historyLimit: string;
}

export const EMPTY_BOT: BotValues = {
  name: "",
  platform: "telegram",
  token: "",
  backendName: "",
  modelName: "",
  systemPrompt: "",
  historyLimit: "10",
};

export function validateBot(
  v: BotValues,
  mode: "create" | "edit",
): Partial<Record<keyof BotValues, string>> {
  const e: Partial<Record<keyof BotValues, string>> = {};
  if (!v.name.trim()) e.name = "Name the bot so you can find it later.";
  if (mode === "create" && !v.token.trim()) e.token = "Paste the bot token from BotFather.";
  if (!v.backendName) e.backendName = "Choose the server this bot talks to.";
  const h = Number(v.historyLimit);
  if (!Number.isInteger(h) || h < 0 || h > 100)
    e.historyLimit = "Enter a whole number from 0 to 100.";
  return e;
}

/** Edit leaves the token out when blank, which keeps the stored one. */
export function toBotPayload(v: BotValues) {
  const body: Record<string, unknown> = {
    name: v.name.trim(),
    platform: v.platform,
    backend_name: v.backendName,
    model_name: v.modelName.trim() || null,
    system_prompt: v.systemPrompt.trim() || null,
    history_limit: Number(v.historyLimit),
  };
  if (v.token.trim()) body.token = v.token.trim();
  return body;
}

export function webhookPath(platform: string, id: number) {
  return `/api/v1/bots/${platform}/${id}/webhook/`;
}

// --------------------------------------------------------------------------- //
// Single sign-on (OIDC)
// --------------------------------------------------------------------------- //
export const SSO_ROLES = ["VIEWER", "DEVELOPER", "MANAGER", "ADMIN"] as const;
export const SSO_ALGS = [
  "RS256",
  "RS384",
  "RS512",
  "PS256",
  "PS384",
  "PS512",
  "ES256",
  "ES384",
  "ES512",
  "EdDSA",
] as const;

export interface SsoRoleMapping {
  group: string;
  role: string;
}

export interface SsoProvider {
  id: string;
  label: string;
  enabled: boolean;
  issuer: string;
  discovery_url: string | null;
  client_id: string;
  /** Masked by the server; echoing it back keeps the stored secret. */
  client_secret: string;
  has_client_secret: boolean;
  scopes: string;
  allowed_algs: string[];
  email_claim: string;
  groups_claim: string | null;
  role_mappings: SsoRoleMapping[];
  default_role: string;
  require_group_match: boolean;
  auto_provision: boolean;
  link_existing: boolean;
  trust_email: boolean;
  allowed_domains: string[];
  allowed_tenants: string[];
  rp_logout: boolean;
  redirect_uri: string;
}

export interface SsoForm {
  id: string;
  label: string;
  enabled: boolean;
  issuer: string;
  discoveryUrl: string;
  clientId: string;
  clientSecret: string;
  scopes: string;
  algs: string;
  emailClaim: string;
  groupsClaim: string;
  mappings: SsoRoleMapping[];
  defaultRole: string;
  requireGroupMatch: boolean;
  autoProvision: boolean;
  linkExisting: boolean;
  trustEmail: boolean;
  domains: string;
  tenants: string;
  rpLogout: boolean;
}

export const EMPTY_SSO: SsoForm = {
  id: "",
  label: "",
  enabled: true,
  issuer: "",
  discoveryUrl: "",
  clientId: "",
  clientSecret: "",
  scopes: "openid email profile",
  algs: "RS256",
  emailClaim: "email",
  groupsClaim: "groups",
  mappings: [],
  defaultRole: "VIEWER",
  requireGroupMatch: false,
  autoProvision: false,
  linkExisting: false,
  trustEmail: false,
  domains: "",
  tenants: "",
  rpLogout: false,
};

export function ssoFormFrom(p: SsoProvider): SsoForm {
  return {
    id: p.id,
    label: p.label,
    enabled: p.enabled,
    issuer: p.issuer,
    discoveryUrl: p.discovery_url ?? "",
    clientId: p.client_id,
    clientSecret: p.client_secret,
    scopes: p.scopes,
    algs: p.allowed_algs.join(", "),
    emailClaim: p.email_claim,
    groupsClaim: p.groups_claim ?? "",
    mappings: p.role_mappings.map((m) => ({ ...m })),
    defaultRole: p.default_role,
    requireGroupMatch: p.require_group_match,
    autoProvision: p.auto_provision,
    linkExisting: p.link_existing,
    trustEmail: p.trust_email,
    domains: p.allowed_domains.join(", "),
    tenants: p.allowed_tenants.join(", "),
    rpLogout: p.rp_logout,
  };
}

const splitList = (v: string) =>
  v
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);

export const SSO_SLUG = /^[a-z0-9][a-z0-9-]{0,62}$/;

export function validateSso(
  v: SsoForm,
  mode: "create" | "edit",
): Partial<Record<keyof SsoForm, string>> {
  const e: Partial<Record<keyof SsoForm, string>> = {};
  if (mode === "create" && !SSO_SLUG.test(v.id))
    e.id = "Use lowercase letters, digits and dashes, for example keycloak.";
  if (!v.label.trim()) e.label = "Name the button users will see.";
  if (!/^https?:\/\/\S+$/.test(v.issuer.trim()))
    e.issuer = "Enter the issuer URL exactly as the provider reports it.";
  if (v.discoveryUrl.trim() && !/^https?:\/\/\S+$/.test(v.discoveryUrl.trim()))
    e.discoveryUrl = "Enter a full URL or leave it empty.";
  if (!v.clientId.trim()) e.clientId = "Paste the client ID from the provider.";
  if (!splitList(v.scopes).includes("openid")) e.scopes = "Scopes must include openid.";
  const algs = splitList(v.algs);
  if (algs.length === 0 || algs.some((a) => !(SSO_ALGS as readonly string[]).includes(a)))
    e.algs = `Use asymmetric algorithms only: ${SSO_ALGS.join(", ")}.`;
  if (v.issuer.includes("{tenantid}") && splitList(v.tenants).length === 0)
    e.tenants = "A {tenantid} issuer needs at least one allowed tenant ID.";
  if (v.autoProvision && splitList(v.domains).length === 0 && splitList(v.tenants).length === 0)
    e.domains =
      "Creating accounts on first sign-in needs at least one allowed email domain or tenant ID.";
  if (v.mappings.some((m) => !m.group.trim())) e.mappings = "Every mapping row needs a group.";
  return e;
}

export function toSsoPayload(v: SsoForm, mode: "create" | "edit") {
  const body: Record<string, unknown> = {
    label: v.label.trim(),
    enabled: v.enabled,
    issuer: v.issuer.trim(),
    discovery_url: v.discoveryUrl.trim() || null,
    client_id: v.clientId.trim(),
    scopes: splitList(v.scopes).join(" "),
    allowed_algs: splitList(v.algs),
    email_claim: v.emailClaim.trim() || "email",
    groups_claim: v.groupsClaim.trim() || null,
    role_mappings: v.mappings.map((m) => ({ group: m.group.trim(), role: m.role })),
    default_role: v.defaultRole,
    require_group_match: v.requireGroupMatch,
    auto_provision: v.autoProvision,
    link_existing: v.linkExisting,
    trust_email: v.trustEmail,
    allowed_domains: splitList(v.domains),
    allowed_tenants: splitList(v.tenants),
    rp_logout: v.rpLogout,
  };
  if (mode === "create") body.id = v.id.trim();
  // Blank on edit, or the server's mask echoed back, keeps the stored secret.
  if (v.clientSecret.trim()) body.client_secret = v.clientSecret.trim();
  return body;
}
