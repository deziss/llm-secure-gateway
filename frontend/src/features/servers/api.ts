import { queryOptions } from "@tanstack/react-query";
import type { Overview } from "@/features/dashboard/api";
import { api } from "@/lib/api";
import { withCsrf } from "@/lib/csrf";
import { formatDetail } from "@/lib/errors";

/** Server rows as the gateway returns them (LLMBackend / ModelServer). API keys come back masked. */
export interface ModelServer {
  name: string;
  base_url: string;
  backend_type: string;
  server_type: string;
  api_key: string | null;
  models: string[];
  fallback_urls: string[];
  allowed_endpoints: string[];
  translation_mode: TranslationMode;
  normalize_thinking: boolean;
  weight: number;
  gpu_host: string | null;
  gpu_indices: number[] | null;
  metrics_url: string | null;
  dashboard_url: string | null;
  /** Per-model options keyed by model name (2.7.2). */
  model_options?: Record<string, ModelOptionsRaw> | null;
  created_at: string;
  updated_at: string | null;
}

/** Wire shape of one model's options (see backends router `_clean_model_options`). */
export interface ModelOptionsRaw {
  text_only?: boolean;
  max_context?: number;
  context_fallback?: string;
}

export type TranslationMode = "none" | "anthropic_to_openai" | "openai_to_anthropic";

export interface HealthResult {
  backend: string;
  status: "healthy" | "unreachable";
  base_url: string;
  backend_type: string;
  checked_path?: string;
  http_status?: number;
  models: string[];
}

export type CircuitState = "closed" | "open" | "half_open" | "idle" | (string & {});

export interface CircuitRow {
  name: string;
  backend_type: string;
  models: number;
  state: CircuitState;
  avg_latency_ms: number | null;
}

export interface PullLine {
  status?: string;
  digest?: string;
  total?: number;
  completed?: number;
  error?: string;
}

export const enc = (s: string) => encodeURIComponent(s);

export const serversKeys = {
  list: ["servers", "list"] as const,
  circuit: ["servers", "circuit"] as const,
};

export const serversQuery = queryOptions({
  queryKey: serversKeys.list,
  queryFn: () => api<ModelServer[]>("/admin/servers?limit=500"),
});

/** Circuit state per server comes from the dashboard overview (same source as the fleet board). */
export const circuitQuery = queryOptions({
  queryKey: serversKeys.circuit,
  queryFn: async () =>
    (await api<Overview>("/admin/dashboard/overview?range=1h")).backends as CircuitRow[],
  refetchInterval: 30_000,
});

export const probeHealth = (name: string) =>
  api<HealthResult>(`/admin/servers/${enc(name)}/health`, {
    signal: AbortSignal.timeout(8_000),
  });

/**
 * Streams the Ollama pull (NDJSON). The gateway reports upstream failures as an
 * `{"error": ...}` line inside a 200 response, so that line is turned into a thrown error here.
 */
export async function pullModel(
  name: string,
  model: string,
  onLine: (line: PullLine) => void,
): Promise<void> {
  const res = await fetch(
    `/admin/servers/${enc(name)}/pull`,
    withCsrf({
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/x-ndjson" },
      body: JSON.stringify({ name: model }),
    }),
  );
  if (!res.ok || !res.body) {
    const text = await res.text().catch(() => "");
    let body: unknown = text;
    try {
      body = JSON.parse(text);
    } catch {
      /* plain text */
    }
    throw new Error(formatDetail(body, `Pull failed (${res.status})`));
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const handle = (raw: string) => {
    const trimmed = raw.trim();
    if (!trimmed) return;
    const line = JSON.parse(trimmed) as PullLine;
    if (line.error) throw new Error(line.error);
    onLine(line);
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split("\n");
    buffer = parts.pop() ?? "";
    for (const part of parts) handle(part);
  }
  handle(buffer);
}
