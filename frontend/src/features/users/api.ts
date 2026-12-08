import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";

/** Role values exactly as the API stores them. */
export type RoleValue = "ADMIN" | "MANAGER" | "DEVELOPER" | "VIEWER";

export interface GatewayUser {
  id: string;
  email: string;
  is_active: boolean;
  is_superuser: boolean;
  is_verified: boolean;
  role: RoleValue | null;
  created_at: string;
  last_login: string | null;
}

export const usersQuery = queryOptions({
  queryKey: ["users", "list"],
  queryFn: () => api<GatewayUser[]>("/admin/users?limit=1000"),
});

export const createUser = (body: {
  email: string;
  password: string;
  role: RoleValue;
  is_active: boolean;
}) => api<GatewayUser>("/admin/users", { method: "POST", body });

/** Send only the fields that changed: the API refuses a self-edit that touches role or active. */
export const updateUser = (id: string, body: { role?: RoleValue; is_active?: boolean }) =>
  api(`/admin/users/${encodeURIComponent(id)}`, { method: "PATCH", body });

export const resetUserPassword = (id: string, password: string) =>
  api(`/admin/users/${encodeURIComponent(id)}/reset-password`, {
    method: "POST",
    body: { password },
  });

export const deleteUser = (id: string) =>
  api(`/admin/users/${encodeURIComponent(id)}`, { method: "DELETE" });
