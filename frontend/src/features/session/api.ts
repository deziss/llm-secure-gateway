import { queryOptions, useSuspenseQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";

export type Role = "admin" | "manager" | "developer" | "viewer" | (string & {});

export interface UILimits {
  max_projects: number | null;
  max_backends: number | null;
  max_keys: number | null;
}

export interface UIUsage {
  projects: number;
  backends: number;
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
}

export const uiContextQuery = queryOptions({
  queryKey: ["ui-context"],
  queryFn: () => api<UIContext>("/admin/ui/context", { allow401: true }),
  staleTime: 60_000,
});

export const useUIContext = () => useSuspenseQuery(uiContextQuery).data;

/** A missing capability means "open": an unresponsive license layer only costs lock states. */
export const hasCap = (ctx: UIContext, cap: string) => ctx.caps[cap] !== false;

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
}
