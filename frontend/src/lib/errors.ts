/** Error thrown by the API client. `detail` is FastAPI's error body when present. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: unknown,
  ) {
    super(formatDetail(detail, `Request failed (${status})`));
    this.name = "ApiError";
  }
}

type ValidationItem = { loc?: unknown[]; msg?: string };

/** Flattens strings, `{detail: string}` and FastAPI 422 arrays into one readable line. */
export function formatDetail(body: unknown, fallback: string): string {
  if (!body) return fallback;
  if (typeof body === "string") return body;
  if (typeof body !== "object") return fallback;
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  // OpenAI-style errors: {detail: {error: {message}}} or {error: {message}}.
  const nested = (detail ?? body) as { error?: { message?: unknown } };
  if (typeof nested?.error?.message === "string") return nested.error.message;
  if (Array.isArray(detail)) {
    return detail
      .map((item: ValidationItem) => {
        const field = item.loc?.at(-1);
        const msg = item.msg ?? "Invalid value";
        return field && field !== "body" ? `${String(field)}: ${msg}` : msg;
      })
      .join(", ");
  }
  return fallback;
}
