import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { withCsrf } from "@/lib/csrf";

/** One model server as /admin/servers returns it (masked keys, no secrets). */
export interface GatewayServer {
  name: string;
  backend_type: string;
  base_url?: string;
  models: string[];
}

/** One row of /admin/models (the unified catalogue across servers). */
export interface ModelRow {
  model: string;
  backend: string;
  backend_type: string;
}

/** Any signed-in role can read these; the playgrounds are open to everyone. */
export const playgroundKeys = {
  servers: ["playground", "servers"] as const,
  models: ["playground", "models"] as const,
};

export const serversQuery = queryOptions({
  queryKey: playgroundKeys.servers,
  queryFn: () => api<GatewayServer[]>("/admin/servers?limit=500"),
  staleTime: 30_000,
});

export const modelsQuery = queryOptions({
  queryKey: playgroundKeys.models,
  queryFn: () => api<{ models: ModelRow[]; total: number }>("/admin/models?limit=500"),
  staleTime: 30_000,
});

/** Unique model names offered by servers of one type, in server order. */
export function modelsOfType(servers: readonly GatewayServer[], type: string): string[] {
  const out: string[] = [];
  for (const s of servers) {
    if (s.backend_type.toLowerCase() !== type.toLowerCase()) continue;
    for (const m of s.models ?? []) if (!out.includes(m)) out.push(m);
  }
  return out;
}

/** HTTP headers must be ISO-8859-1; copy-pasted keys can carry other characters. */
export function sanitizeHeader(value: string): string {
  return Array.from(value)
    .filter((c) => c.charCodeAt(0) <= 0xff)
    .join("")
    .trim();
}

export class GatewayError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "GatewayError";
  }
}

export interface GatewayCall {
  method?: string;
  body?: unknown;
  /** Gateway project key. Empty means the signed-in session is used. */
  apiKey?: string;
  signal?: AbortSignal;
}

/**
 * Calls a gateway data route (/provider, /direct, /v1). The session cookie is
 * always sent; a pasted key is added as a Bearer token, exactly like the legacy
 * pages did. Throws GatewayError for non-2xx answers and a readable error when
 * the gateway cannot be reached. An aborted call rethrows the AbortError.
 */
export async function gatewayFetch(path: string, call: GatewayCall = {}): Promise<Response> {
  const headers = new Headers();
  if (call.body !== undefined) headers.set("Content-Type", "application/json");
  const key = call.apiKey ? sanitizeHeader(call.apiKey) : "";
  if (key) headers.set("Authorization", `Bearer ${key}`);
  const init: RequestInit = {
    method: call.method ?? (call.body === undefined ? "GET" : "POST"),
    headers,
    signal: call.signal,
    body: call.body === undefined ? undefined : JSON.stringify(call.body),
  };
  try {
    return await fetch(path, withCsrf(init));
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new Error("Couldn't reach the gateway. Check it is running, then try again.");
  }
}

/** Reads the body of a failed answer into a GatewayError with the server's message. */
export async function gatewayFailure(res: Response): Promise<GatewayError> {
  const text = await res.text().catch(() => "");
  return new GatewayError(res.status, `HTTP ${res.status}: ${errorText(text) || res.statusText}`);
}

/** FastAPI `detail`, OpenAI-style `error.message`, or the raw text. */
export function errorText(raw: string): string {
  if (!raw) return "";
  try {
    const j = JSON.parse(raw) as Record<string, unknown>;
    const detail = j.detail ?? (j.error as { message?: unknown } | undefined)?.message ?? j.message;
    if (typeof detail === "string") return detail;
    if (detail !== undefined) return JSON.stringify(detail);
  } catch {
    /* not JSON */
  }
  return raw;
}

/** Splits a streamed body into lines. The final partial line is flushed at the end. */
export async function* readLines(body: ReadableStream<Uint8Array>): AsyncGenerator<string> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";
    for (const line of lines) yield line;
  }
  buffer += decoder.decode();
  if (buffer.trim()) yield buffer;
}

export const isAbort = (err: unknown) => err instanceof DOMException && err.name === "AbortError";
