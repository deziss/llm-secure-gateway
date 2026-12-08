import type { GatewayUser, RoleValue } from "./api";

export const ROLE_OPTIONS: { value: RoleValue; label: string }[] = [
  { value: "VIEWER", label: "Viewer" },
  { value: "DEVELOPER", label: "Developer" },
  { value: "MANAGER", label: "Manager" },
  { value: "ADMIN", label: "Admin" },
];

export const ROLE_LABEL: Record<string, string> = Object.fromEntries(
  ROLE_OPTIONS.map((r) => [r.value, r.label]),
);

export const MIN_PASSWORD = 8;

/** The API stores roles upper-case; the session context uses lower-case. */
export const norm = (r: string | null | undefined) => (r ?? "").toLowerCase();

export interface Actor {
  id: string;
  role: string;
  is_superuser?: boolean;
}

export function isAdminLike(a: { role: string | null; is_superuser?: boolean }) {
  return Boolean(a.is_superuser) || norm(a.role) === "admin";
}

/** Mirrors _check_user_update_allowed in routers/users.py. */
export function canEditUser(actor: Actor, target: GatewayUser): boolean {
  if (actor.id === target.id) return true; // self edit allowed, but role and active are locked
  if (norm(actor.role) === "admin" || actor.is_superuser) return true;
  if (isAdminLike(target)) return false;
  if (norm(target.role) === "manager") return false;
  return true;
}

/** Roles the actor may assign. Admins get all; managers get Developer and Viewer. */
export function assignableRoles(actor: Actor): RoleValue[] {
  if (norm(actor.role) === "admin" || actor.is_superuser)
    return ["ADMIN", "MANAGER", "DEVELOPER", "VIEWER"];
  return ["DEVELOPER", "VIEWER"];
}

export function isSelf(actor: Actor, target: GatewayUser) {
  return actor.id === target.id;
}

export function validateEmail(v: string): string | undefined {
  if (!v.trim()) return "Enter an email address.";
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v.trim())) return "Enter a valid email address.";
  return undefined;
}

export function validatePassword(v: string): string | undefined {
  if (v.length < MIN_PASSWORD) return `Use at least ${MIN_PASSWORD} characters.`;
  return undefined;
}

/** Build the PATCH body from the edit form: only changed role / active values. */
export function userPatch(
  initial: { role: RoleValue | null; is_active: boolean },
  next: { role: RoleValue; is_active: boolean },
): { role?: RoleValue; is_active?: boolean } {
  const patch: { role?: RoleValue; is_active?: boolean } = {};
  if (next.role !== initial.role) patch.role = next.role;
  if (next.is_active !== initial.is_active) patch.is_active = next.is_active;
  return patch;
}
