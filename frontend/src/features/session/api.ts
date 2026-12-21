import { queryOptions, useSuspenseQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type Role = "admin" | "manager" | "developer" | "viewer" | (string & {});

export interface UILimits {
  max_projects: number | null;
  max_backends: number | null;
  max_keys: number | null;
  /** GPU hosts the live boards may monitor; null is unlimited. */
  max_gpu_hosts?: number | null;
}

export interface UIUsage {
  projects: number;
  backends: number;
  gpu_hosts?: number;
}

export interface UISupport {
  contact_name: string;
  email: string;
  support_url: string;
  docs_url: string;
  notes: string;
}

export interface UIContext {
  version: string;
  user: { id: string; email: string; role: Role; is_superuser: boolean } | null;
  caps: Record<string, boolean>;
  tier: string;
  registration: boolean;
  remember_days: number;
  allow_insecure_http: boolean;
  scope_options: { value: string; help: string }[];
  limits?: UILimits;
  usage?: UIUsage;
  /** Public contact & support metadata shown on /guides?tab=support. */
  support?: UISupport;
  /** Enabled OIDC providers for the sign-in buttons (empty without the "sso" capability). */
  sso_providers?: { id: string; label: string }[];
  /** False under SSO-only: the password form is only an admin fallback. */
  password_login?: boolean;
  /** Provider that started the current session, if it was an SSO sign-in. */
  sso_session?: string | null;
}

export const uiContextQuery = queryOptions({
  queryKey: ["ui-context"],
  queryFn: () => api<UIContext>("/admin/ui/context", { allow401: true }),
  staleTime: 60_000,
});

export const useUIContext = () => useSuspenseQuery(uiContextQuery).data;

/** A missing capability means "open": an unresponsive license layer only costs lock states. */
export const hasCap = (ctx: UIContext, cap: string) => ctx.caps[cap] !== false;

/**
 * How much observability this plan serves: `full` (history, nodes, traces), `live` (the
 * in-memory model and GPU boards, Community) or `off`. Mirrors the gateway's `obs_mode()`.
 */
export type ObsMode = "full" | "live" | "off";
export const obsMode = (ctx: UIContext): ObsMode =>
  hasCap(ctx, "observability") ? "full" : hasCap(ctx, "observability_live") ? "live" : "off";

export const ROLE_RANK: Record<string, number> = { viewer: 0, developer: 1, manager: 2, admin: 3 };
export const atLeast = (ctx: UIContext, role: Role) =>
  (ROLE_RANK[ctx.user?.role ?? ""] ?? -1) >= (ROLE_RANK[role] ?? 99);

export async function login(email: string, password: string, remember: boolean) {
  const form = new URLSearchParams({ username: email, password });
  const path = remember ? "/auth/cookie-remember/login" : "/auth/cookie/login";
  await api(path, { method: "POST", body: form, allow401: true });
}

export async function logout() {
  await api("/auth/cookie/logout", { method: "POST", allow401: true }).catch(() => {});
  // Clears the SSO session hint and, when the provider has RP-initiated logout
  // on, answers the IdP's end-session URL so the IdP session ends too.
  const sso = await api<{ redirect: string | null }>("/auth/sso/end-session", {
    method: "POST",
    allow401: true,
  }).catch(() => null);
  if (sso?.redirect && /^https?:\/\//.test(sso.redirect)) window.location.assign(sso.redirect);
}

/** Starts the OIDC flow: a full-page navigation, the gateway redirects to the IdP. */
export function ssoLoginUrl(providerId: string, next: string, remember: boolean) {
  const q = new URLSearchParams({ next, remember: remember ? "true" : "false" });
  return `/auth/sso/${encodeURIComponent(providerId)}/login?${q}`;
}
