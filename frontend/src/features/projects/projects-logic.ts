import type { Owner, OwnerType } from "./api";

export const TYPE_LABEL: Record<OwnerType, string> = { user: "Personal", project: "Team" };

export const TYPE_OPTIONS: { value: OwnerType; label: string }[] = [
  { value: "user", label: "Personal" },
  { value: "project", label: "Team / service" },
];

/** Allowed range for a project's max active keys (legacy edit modal). */
export const KEY_MAX_MIN = 1;
export const KEY_MAX_MAX = 100;

export interface ProjectFormValues {
  id: string;
  name: string;
  email: string;
  type: OwnerType;
  description: string;
  maxKeys: string;
  blockEndpoints: boolean;
  isActive: boolean;
}

export type ProjectFormErrors = Partial<Record<keyof ProjectFormValues, string>>;

export const EMPTY_PROJECT: ProjectFormValues = {
  id: "",
  name: "",
  email: "",
  type: "project",
  description: "",
  maxKeys: "5",
  blockEndpoints: true,
  isActive: true,
};

export function projectToForm(o: Owner): ProjectFormValues {
  return {
    id: o.id,
    name: o.name,
    email: o.email ?? "",
    type: o.type,
    description: o.description ?? "",
    maxKeys: String(o.max_keys),
    blockEndpoints: o.block_endpoints,
    isActive: o.is_active,
  };
}

/** Field-level checks, mirroring the legacy modal rules. `create` adds the Project ID rule. */
export function validateProject(v: ProjectFormValues, create: boolean): ProjectFormErrors {
  const errors: ProjectFormErrors = {};
  if (create && !v.id.trim()) errors.id = "Enter a project ID. It must be unique.";
  if (!v.name.trim()) errors.name = "Enter a display name.";
  if (v.email.trim() && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v.email.trim()))
    errors.email = "Enter a valid email, or leave it empty.";
  const max = Number(v.maxKeys);
  if (!Number.isInteger(max) || max < KEY_MAX_MIN || max > KEY_MAX_MAX)
    errors.maxKeys = `Enter a whole number from ${KEY_MAX_MIN} to ${KEY_MAX_MAX}.`;
  return errors;
}

export function projectBody(v: ProjectFormValues, create: boolean) {
  return {
    ...(create ? { id: v.id.trim() } : {}),
    name: v.name.trim(),
    email: v.email.trim() || null,
    type: v.type,
    description: v.description.trim() || null,
    max_keys: Number(v.maxKeys),
    block_endpoints: v.blockEndpoints,
    ...(create ? {} : { is_active: v.isActive }),
  };
}

/**
 * Who the project is linked to (OwnerResponse.user_id, since 2.0). Older gateways
 * omit the field; then we return null and the row shows no link line at all.
 */
export function ownerLinkLabel(
  o: Pick<Owner, "user_id">,
  currentUserId: string | undefined,
  emailById: ReadonlyMap<string, string>,
): string | null {
  if (!("user_id" in o)) return null;
  if (!o.user_id) return "Service · no linked user";
  if (o.user_id === currentUserId) return "Linked to you";
  return `User: ${emailById.get(o.user_id) ?? o.user_id}`;
}

export function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  const letters =
    parts.length >= 2 ? (parts[0]?.[0] ?? "") + (parts[1]?.[0] ?? "") : name.trim().slice(0, 2);
  return letters.toUpperCase() || "?";
}

/** Keys the Keys dialog counts as live (rotated-out keys stay listed until revoked). */
export function activeKeys<T extends { is_active: boolean }>(keys: readonly T[]): T[] {
  return keys.filter((k) => k.is_active);
}

/** Parse a "a, b, *" text box into a model list, dropping blanks. */
export function parseModels(text: string): string[] {
  return text
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}
