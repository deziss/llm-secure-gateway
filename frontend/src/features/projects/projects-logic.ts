import type { ApiKey, Owner, OwnerType } from "./api";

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
  monthlyBudget: string;
  rateLimitRpm: string;
  rateLimitTpm: string;
  maxConcurrency: string;
  blockEndpoints: boolean;
  isActive: boolean;
}

/**
 * A rate-limit box: blank inherits (null), a whole number sets the limit, and 0
 * means unlimited. Shared by the project form and the key dialogs, whose limits
 * mean the same thing one tier apart.
 */
export function parseLimit(text: string): number | null {
  const t = text.trim();
  if (t === "") return null;
  const n = Number(t);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

export function limitError(text: string): string | undefined {
  if (text.trim() === "") return undefined;
  return parseLimit(text) === null
    ? "Enter a whole number of 0 or more, or leave blank."
    : undefined;
}

/** Stored limit -> input text. null (inherit) and undefined both show blank. */
export function limitToText(value: number | null | undefined): string {
  return value == null ? "" : String(value);
}

export type ProjectFormErrors = Partial<Record<keyof ProjectFormValues, string>>;

export const EMPTY_PROJECT: ProjectFormValues = {
  id: "",
  name: "",
  email: "",
  type: "project",
  description: "",
  maxKeys: "5",
  monthlyBudget: "",
  rateLimitRpm: "",
  rateLimitTpm: "",
  maxConcurrency: "",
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
    monthlyBudget: o.monthly_budget_usd == null ? "" : String(o.monthly_budget_usd),
    rateLimitRpm: limitToText(o.rate_limit_rpm),
    rateLimitTpm: limitToText(o.rate_limit_tpm),
    maxConcurrency: limitToText(o.max_concurrency),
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
  if (v.monthlyBudget.trim() !== "") {
    const budget = Number(v.monthlyBudget);
    if (!Number.isFinite(budget) || budget < 0)
      errors.monthlyBudget = "Enter a number of 0 or more, or leave blank.";
  }
  const rpm = limitError(v.rateLimitRpm);
  if (rpm) errors.rateLimitRpm = rpm;
  const tpm = limitError(v.rateLimitTpm);
  if (tpm) errors.rateLimitTpm = tpm;
  const conc = limitError(v.maxConcurrency);
  if (conc) errors.maxConcurrency = conc;
  return errors;
}

export function projectBody(v: ProjectFormValues, create: boolean) {
  const budgetText = v.monthlyBudget.trim();
  return {
    ...(create ? { id: v.id.trim() } : {}),
    name: v.name.trim(),
    email: v.email.trim() || null,
    type: v.type,
    description: v.description.trim() || null,
    max_keys: Number(v.maxKeys),
    monthly_budget_usd: budgetText === "" ? null : Number(budgetText),
    // Sent every save so clearing a box hands the project back to the gateway default.
    rate_limit_rpm: parseLimit(v.rateLimitRpm),
    rate_limit_tpm: parseLimit(v.rateLimitTpm),
    max_concurrency: parseLimit(v.maxConcurrency),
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

/**
 * What a key is actually held to, with whether any part came from the project.
 * Returns null when nothing is capped, so the caller can skip the badge.
 */
export function keyLimitSummary(
  k: Pick<ApiKey, "rate_limit_rpm" | "rate_limit_tpm" | "max_concurrency">,
  owner: Pick<Owner, "rate_limit_rpm" | "rate_limit_tpm" | "max_concurrency">,
): { parts: string[]; inherited: boolean } | null {
  const rpm = k.rate_limit_rpm ?? owner.rate_limit_rpm;
  const tpm = k.rate_limit_tpm ?? owner.rate_limit_tpm;
  const conc = k.max_concurrency ?? owner.max_concurrency;
  const parts: string[] = [];
  if (rpm != null) parts.push(`${rpm} rpm`);
  if (tpm != null) parts.push(`${tpm} tpm`);
  if (conc != null) parts.push(`${conc} in flight`);
  if (parts.length === 0) return null;
  const inherited =
    (k.rate_limit_rpm == null && owner.rate_limit_rpm != null) ||
    (k.rate_limit_tpm == null && owner.rate_limit_tpm != null) ||
    (k.max_concurrency == null && owner.max_concurrency != null);
  return { parts, inherited };
}
