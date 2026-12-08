import { withCsrf } from "./csrf";
import { ApiError } from "./errors";

type Json = Record<string, unknown> | unknown[];

export type ApiInit = Omit<RequestInit, "body"> & {
  body?: Json | FormData | URLSearchParams;
  /** Skip the global "session expired" redirect (login form, bootstrap call). */
  allow401?: boolean;
};

let onUnauthorized: () => void = () => {};

/** Set once by the router: what to do when an authenticated call answers 401. */
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn;
}

/** Thin fetch wrapper: cookies + CSRF, JSON in/out, ApiError on non-2xx. */
export async function api<T = unknown>(path: string, init: ApiInit = {}): Promise<T> {
  const { body, allow401, ...rest } = init;
  const headers = new Headers(rest.headers);
  let payload: BodyInit | undefined;
  if (body instanceof FormData || body instanceof URLSearchParams) {
    payload = body;
  } else if (body !== undefined) {
    headers.set("Content-Type", "application/json");
    payload = JSON.stringify(body);
  }
  headers.set("Accept", "application/json");

  const res = await fetch(path, withCsrf({ ...rest, headers, body: payload }));
  if (res.status === 401 && !allow401) onUnauthorized();
  if (!res.ok) {
    const text = await res.text();
    let detail: unknown = text;
    try {
      detail = JSON.parse(text);
    } catch {
      /* plain-text error body */
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  const type = res.headers.get("content-type") ?? "";
  return (type.includes("json") ? res.json() : res.text()) as Promise<T>;
}
