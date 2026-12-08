import { ApiError } from "@/lib/errors";

export const MIN_PASSWORD = 8;

export function passwordError(v: string): string | undefined {
  if (v.length < MIN_PASSWORD) return `Use at least ${MIN_PASSWORD} characters.`;
  return undefined;
}

export function emailError(v: string): string | undefined {
  if (!v.trim()) return "Enter your email address.";
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(v.trim())) return "Enter a valid email address.";
  return undefined;
}

/** fastapi-users puts a {code, reason} object in detail for password rejections. */
function detailOf(err: ApiError): { code?: string; reason?: string } | string | undefined {
  const d = (err.detail as { detail?: unknown } | undefined)?.detail;
  if (typeof d === "string") return d;
  if (d && typeof d === "object") return d as { code?: string; reason?: string };
  return undefined;
}

export function registerErrorMessage(err: unknown): string {
  if (!(err instanceof ApiError))
    return "Can't reach the gateway. Check the connection and try again.";
  if (err.status === 403)
    return "Registration is turned off on this gateway. Ask an admin for an account.";
  if (err.status === 429) return "Too many attempts. Wait a few minutes and try again.";
  const d = detailOf(err);
  if (
    d === "REGISTER_USER_ALREADY_EXISTS" ||
    (typeof d === "object" && d.code === "REGISTER_USER_ALREADY_EXISTS")
  )
    return "An account with this email already exists. Sign in instead.";
  if (typeof d === "object" && d.code === "REGISTER_INVALID_PASSWORD")
    return d.reason ?? "The password does not meet the rules.";
  if (typeof d === "string" && /invite/i.test(d)) return d;
  return `Registration failed (HTTP ${err.status}). Try again.`;
}

export function resetErrorMessage(err: unknown): string {
  if (!(err instanceof ApiError))
    return "Can't reach the gateway. Check the connection and try again.";
  const d = detailOf(err);
  if (typeof d === "object" && d.code === "RESET_PASSWORD_INVALID_PASSWORD")
    return d.reason ?? "The password does not meet the rules.";
  if (err.status === 400 || (typeof d === "string" && /token/i.test(d)))
    return "This reset link is no longer valid. Request a new one.";
  return `Password could not be reset (HTTP ${err.status}). Try again.`;
}
