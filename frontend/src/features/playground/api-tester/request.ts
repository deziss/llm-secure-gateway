import { gatewayFailure, gatewayFetch, isAbort, readLines } from "../api";

export type RoutingMode = "standard" | "direct";

export const PROVIDERS = [
  { value: "ollama", label: "Ollama" },
  { value: "openai", label: "OpenAI" },
  { value: "vllm", label: "vLLM" },
  { value: "anthropic", label: "Anthropic" },
  { value: "google", label: "Google (Gemini)" },
  { value: "groq", label: "Groq" },
  { value: "custom", label: "Custom" },
] as const;

export const METHODS = ["POST", "GET", "PUT", "DELETE"] as const;

export interface EndpointOption {
  value: string;
  label: string;
}

const CHAT: EndpointOption = { value: "v1/chat/completions", label: "v1/chat/completions (Chat)" };
const MODELS: EndpointOption = { value: "v1/models", label: "v1/models (List Models)" };

/** Endpoints offered per server type, as the legacy page listed them. */
export const ENDPOINTS_BY_TYPE: Record<string, EndpointOption[]> = {
  ollama: [
    { value: "api/chat", label: "api/chat (Chat)" },
    { value: "api/generate", label: "api/generate (Generate)" },
    { value: "api/tags", label: "api/tags (List Models)" },
  ],
  vllm: [CHAT, { value: "v1/completions", label: "v1/completions (Generate)" }, MODELS],
  openai: [
    CHAT,
    { value: "v1/completions", label: "v1/completions (Completions)" },
    MODELS,
    { value: "v1/embeddings", label: "v1/embeddings (Embeddings)" },
  ],
  anthropic: [{ value: "v1/messages", label: "v1/messages (Chat)" }],
  google: [CHAT, MODELS],
  groq: [CHAT, MODELS],
  custom: [
    CHAT,
    { value: "api/chat", label: "api/chat (Ollama-style)" },
    MODELS,
    { value: "api/tags", label: "api/tags (List Models)" },
  ],
};

export const endpointsFor = (type: string): EndpointOption[] =>
  ENDPOINTS_BY_TYPE[type.toLowerCase()] ?? ENDPOINTS_BY_TYPE.custom ?? [];

/** Listing endpoints take no body: the form hides model, message and stream. */
const BODYLESS = new Set(["api/tags", "v1/models", "api/version"]);
export const isBodyless = (endpoint: string) => BODYLESS.has(endpoint);

/** Headers the gateway adds to its own answers; highlighted in the Headers tab. */
export const GATEWAY_HEADERS: Record<string, string> = {
  "x-cache": "Gateway response cache: HIT, SEMANTIC-HIT or MISS",
  "x-cache-similarity": "Similarity of the semantic cache match",
  "x-budget-spent": "Spend so far this month for this key/project (USD)",
  "x-budget-limit": "Monthly budget for this key/project (USD)",
};

export interface ApiForm {
  mode: RoutingMode;
  provider: string;
  backend: string;
  endpoint: string;
  method: string;
  model: string;
  message: string;
  stream: boolean;
  /** Raw JSON from the body editor, or null to send the generated body. */
  customBody: string | null;
}

/** Gateway path for the form. Relative, so it works on any host. */
export function buildPath(form: ApiForm): string {
  if (form.mode === "direct") return `/direct/${encodeURIComponent(form.backend)}/${form.endpoint}`;
  return `/${form.provider}/${form.endpoint}`;
}

export function buildBody(form: ApiForm): Record<string, unknown> | null {
  if (isBodyless(form.endpoint)) return null;
  if (form.endpoint === "v1/embeddings") return { model: form.model, input: form.message };
  const takesPrompt = form.endpoint === "api/generate" || form.endpoint === "v1/completions";
  const body: Record<string, unknown> = {
    model: form.model,
    ...(takesPrompt
      ? { prompt: form.message }
      : { messages: [{ role: "user", content: form.message }] }),
    stream: form.stream,
  };
  // Ask OpenAI-compatible servers to append usage to the stream so the timing bar has token counts.
  if (form.stream && ["v1/chat/completions", "v1/completions"].includes(form.endpoint))
    body.stream_options = { include_usage: true };
  // Required by the Anthropic Messages API.
  if (form.endpoint === "v1/messages") body.max_tokens = 1024;
  return body;
}

/** The body that will really be sent. Throws if the custom JSON is invalid. */
export function effectiveBody(form: ApiForm): unknown {
  if (form.customBody !== null) {
    const t = form.customBody.trim();
    if (!t || t === "(no body for this endpoint)") return null;
    return JSON.parse(t);
  }
  return buildBody(form);
}

export function defaultMethodFor(endpoint: string): string {
  return isBodyless(endpoint) ? "GET" : "POST";
}

// ---------------------------------------------------------------------------
// Copy as code. The key is always a placeholder: the environment variable.
// ---------------------------------------------------------------------------

const pyLiteral = (v: unknown, ind = 4): string => {
  if (v === null) return "None";
  if (v === true) return "True";
  if (v === false) return "False";
  if (typeof v === "number") return String(v);
  if (typeof v === "string") return JSON.stringify(v);
  const pad = " ".repeat(ind + 4);
  const end = " ".repeat(ind);
  if (Array.isArray(v)) {
    return v.length
      ? `[\n${v.map((x) => pad + pyLiteral(x, ind + 4)).join(",\n")},\n${end}]`
      : "[]";
  }
  const entries = Object.entries(v as Record<string, unknown>);
  return entries.length
    ? `{\n${entries.map(([k, x]) => `${pad}${JSON.stringify(k)}: ${pyLiteral(x, ind + 4)}`).join(",\n")},\n${end}}`
    : "{}";
};

export interface SnippetInput {
  method: string;
  url: string;
  endpoint: string;
  body: unknown;
}

export function curlSnippet({ method, url, body }: SnippetInput): string {
  const stream = !!(body && (body as { stream?: boolean }).stream);
  const json = body ? JSON.stringify(body, null, 2) : null;
  let c = `curl ${stream ? "-N " : ""}-X ${method} '${url}' \\\n  -H 'Content-Type: application/json' \\\n  -H "Authorization: Bearer $LLM_GATEWAY_KEY"`;
  if (json && method !== "GET") c += ` \\\n  -d '${json.replace(/'/g, "'\\''")}'`;
  return c;
}

export function pythonSnippet({ method, url, endpoint, body }: SnippetInput): string {
  const json = body ? JSON.stringify(body) : null;
  const stream = !!(body && (body as { stream?: boolean }).stream);
  const sdkPath = /^v1\/(chat\/completions|completions|embeddings|models)$/.test(endpoint);
  if (sdkPath) {
    const baseUrl = url.slice(0, url.indexOf("/v1/") + 3);
    const call =
      endpoint === "v1/chat/completions"
        ? "client.chat.completions.create"
        : endpoint === "v1/completions"
          ? "client.completions.create"
          : endpoint === "v1/embeddings"
            ? "client.embeddings.create"
            : "client.models.list";
    let c = `import os\nfrom openai import OpenAI\n\nclient = OpenAI(\n    base_url="${baseUrl}",\n    api_key=os.environ["LLM_GATEWAY_KEY"],\n)\n\n`;
    if (call === "client.models.list") {
      c += "for model in client.models.list():\n    print(model.id)\n";
      return c;
    }
    const args = body
      ? Object.entries(body as Record<string, unknown>)
          .map(([k, v]) => `    ${k}=${pyLiteral(v)},`)
          .join("\n")
      : "";
    if (stream) {
      const piece =
        endpoint === "v1/completions" ? "chunk.choices[0].text" : "chunk.choices[0].delta.content";
      c += `stream = ${call}(\n${args}\n)\nfor chunk in stream:\n    if chunk.choices and ${piece}:\n        print(${piece}, end="", flush=True)\n`;
    } else {
      c += `resp = ${call}(\n${args}\n)\nprint(resp)\n`;
    }
    return c;
  }
  let c = `import os\nimport requests\n\nresp = requests.request(\n    "${method}",\n    "${url}",\n    headers={"Authorization": f"Bearer {os.environ['LLM_GATEWAY_KEY']}"},\n`;
  if (json && method !== "GET") c += `    json=${pyLiteral(body)},\n`;
  if (stream)
    c +=
      "    stream=True,\n)\nfor line in resp.iter_lines():\n    if line:\n        print(line.decode())\n";
  else c += ")\nprint(resp.status_code, resp.json())\n";
  return c;
}

export function jsSnippet({ method, url, body }: SnippetInput): string {
  const json = body ? JSON.stringify(body, null, 2) : null;
  const stream = !!(body && (body as { stream?: boolean }).stream);
  let c = `const res = await fetch("${url}", {\n  method: "${method}",\n  headers: {\n    "Content-Type": "application/json",\n    Authorization: \`Bearer \${process.env.LLM_GATEWAY_KEY}\`,\n  },\n`;
  if (json && method !== "GET") c += `  body: JSON.stringify(${json.replace(/\n/g, "\n  ")}),\n`;
  c += "});\n";
  if (stream) {
    c +=
      "\nconst reader = res.body.getReader();\nconst decoder = new TextDecoder();\nfor (;;) {\n  const { done, value } = await reader.read();\n  if (done) break;\n  process.stdout.write(decoder.decode(value, { stream: true }));\n}\n";
  } else {
    c += "console.log(res.status, await res.json());\n";
  }
  return c;
}

// ---------------------------------------------------------------------------
// Response parsing (OpenAI, Ollama, Anthropic and plain completion shapes).
// ---------------------------------------------------------------------------

export function extractDelta(d: unknown): string {
  if (!d || typeof d !== "object") return "";
  // biome-ignore lint/suspicious/noExplicitAny: loose provider payloads, checked field by field
  const o = d as Record<string, any>;
  if (o.message && typeof o.message.content === "string") return o.message.content;
  const c = Array.isArray(o.choices) ? o.choices[0] : undefined;
  if (c) {
    if (c.delta && typeof c.delta.content === "string") return c.delta.content;
    if (c.message && typeof c.message.content === "string") return c.message.content;
    if (typeof c.text === "string") return c.text;
  }
  if (o.delta && typeof o.delta.text === "string") return o.delta.text;
  if (Array.isArray(o.content))
    return o.content.map((b: { text?: string }) => b.text || "").join("");
  if (typeof o.response === "string") return o.response;
  return "";
}

export interface Usage {
  in?: number;
  out?: number;
}

export function extractUsage(d: unknown, usage: Usage = {}): Usage {
  if (!d || typeof d !== "object") return usage;
  // biome-ignore lint/suspicious/noExplicitAny: loose provider payloads, checked field by field
  const o = d as Record<string, any>;
  const u = o.usage;
  if (u) {
    if (u.prompt_tokens != null) usage.in = u.prompt_tokens;
    if (u.completion_tokens != null) usage.out = u.completion_tokens;
    if (u.input_tokens != null) usage.in = u.input_tokens;
    if (u.output_tokens != null) usage.out = u.output_tokens;
  }
  if (o.message?.usage) extractUsage(o.message, usage);
  if (o.prompt_eval_count != null) usage.in = o.prompt_eval_count;
  if (o.eval_count != null) usage.out = o.eval_count;
  return usage;
}

// ---------------------------------------------------------------------------
// Sending
// ---------------------------------------------------------------------------

export interface StreamEvent {
  ms: number;
  line: string;
}

export interface ApiResult {
  phase: "connecting" | "receiving" | "done" | "error" | "stopped";
  status: number | null;
  headers: [string, string][];
  text: string;
  json: unknown;
  events: StreamEvent[];
  streamed: boolean;
  ttfb: number | null;
  first: number | null;
  total: number | null;
  usage: Usage;
  error: string | null;
}

export const emptyResult = (): ApiResult => ({
  phase: "connecting",
  status: null,
  headers: [],
  text: "",
  json: null,
  events: [],
  streamed: false,
  ttfb: null,
  first: null,
  total: null,
  usage: {},
  error: null,
});

/** Stream rows kept in the UI. Longer streams are cut off here, as the legacy page did. */
export const STREAM_ROW_LIMIT = 2000;

/**
 * Sends the form and reports progress through onUpdate. Resolves with the final
 * state. HTTP errors resolve with phase "error" and the server's message; an
 * abort resolves with phase "stopped" and whatever arrived so far.
 */
export async function sendApi(
  form: ApiForm,
  opts: { apiKey: string; signal: AbortSignal; onUpdate: (r: ApiResult) => void },
): Promise<ApiResult> {
  const t0 = performance.now();
  let r = emptyResult();
  const push = (patch: Partial<ApiResult>) => {
    r = { ...r, ...patch };
    opts.onUpdate(r);
  };
  let body: unknown;
  try {
    body = effectiveBody(form);
  } catch (err) {
    return {
      ...r,
      phase: "error",
      error: `Invalid JSON in the request body: ${(err as Error).message}`,
    };
  }
  const sendsBody = body !== null && body !== undefined && form.method !== "GET";
  try {
    const res = await gatewayFetch(buildPath(form), {
      method: form.method,
      body: sendsBody ? body : undefined,
      apiKey: opts.apiKey,
      signal: opts.signal,
    });
    const ttfb = performance.now() - t0;
    const headers: [string, string][] = [];
    res.headers.forEach((v, k) => {
      headers.push([k, v]);
    });
    push({ status: res.status, headers, ttfb, phase: "receiving" });

    const ctype = (res.headers.get("content-type") ?? "").toLowerCase();
    const isStream =
      !!(body && (body as { stream?: boolean }).stream) &&
      res.ok &&
      !ctype.includes("application/json");

    if (!res.ok) {
      const failure = await gatewayFailure(res);
      const text = await res.text().catch(() => "");
      let parsed: unknown = null;
      try {
        parsed = JSON.parse(text);
      } catch {
        /* not JSON */
      }
      return {
        ...r,
        phase: "error",
        json: parsed,
        text: failure.message,
        total: performance.now() - t0,
        error: failure.message,
      };
    }

    if (isStream && res.body) {
      push({ streamed: true });
      let lastJson: unknown = null;
      const usage: Usage = {};
      let text = "";
      let events: StreamEvent[] = [];
      let first: number | null = null;
      const handle = (line: string) => {
        const trimmed = line.trim();
        if (!trimmed) return;
        const ms = performance.now() - t0;
        if (events.length < STREAM_ROW_LIMIT) events = [...events, { ms, line: trimmed }];
        if (trimmed === "data: [DONE]" || trimmed.startsWith("event:")) return;
        const payload = trimmed.startsWith("data:") ? trimmed.slice(5).trim() : trimmed;
        try {
          const d = JSON.parse(payload);
          lastJson = d;
          extractUsage(d, usage);
          const piece = extractDelta(d);
          if (piece) {
            if (first === null) first = performance.now() - t0;
            text += piece;
          }
        } catch {
          /* not JSON */
        }
      };
      let seen = 0;
      for await (const line of readLines(res.body)) {
        handle(line);
        // Repaint every few lines rather than once per network chunk.
        if (++seen % 8 === 0) push({ text, events, first, usage: { ...usage } });
      }
      const json = {
        note: "Streamed reply. Every event is on the Stream tab; this is the last one.",
        last_event: lastJson,
      };
      return {
        ...r,
        phase: "done",
        text,
        events,
        first,
        usage,
        json,
        total: performance.now() - t0,
      };
    }

    const raw = await res.text();
    let parsed: unknown = null;
    try {
      parsed = JSON.parse(raw);
    } catch {
      /* not JSON */
    }
    if (parsed && typeof parsed === "object") {
      const reply = extractDelta(parsed);
      const usage = extractUsage(parsed, {});
      return {
        ...r,
        phase: "done",
        json: parsed,
        text: reply || JSON.stringify(parsed, null, 2),
        usage,
        first: reply ? (r.ttfb ?? 0) : null,
        total: performance.now() - t0,
      };
    }
    return { ...r, phase: "done", text: raw, total: performance.now() - t0 };
  } catch (err) {
    if (isAbort(err)) return { ...r, phase: "stopped", total: performance.now() - t0 };
    return {
      ...r,
      phase: "error",
      error: (err as Error).message,
      text: (err as Error).message,
      total: performance.now() - t0,
    };
  }
}

/** Speed in tokens per second, from output tokens and the time after the first token. */
export function tokensPerSecond(r: ApiResult): number | null {
  if (!r.usage.out || r.total == null || r.first == null) return null;
  const genMs = r.total - r.first;
  return genMs > 0 ? r.usage.out / (genMs / 1000) : null;
}

// ---------------------------------------------------------------------------
// JSON colouring, tokenised so React escapes every piece.
// ---------------------------------------------------------------------------

export interface JsonToken {
  text: string;
  kind?: "key" | "str" | "num" | "lit";
}

const JSON_TOKEN =
  /("(\\u[a-fA-F0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(\.\d+)?([eE][+-]?\d+)?)/g;

export function jsonTokens(text: string): JsonToken[] {
  const out: JsonToken[] = [];
  let last = 0;
  for (const m of text.matchAll(JSON_TOKEN)) {
    const at = m.index ?? 0;
    if (at > last) out.push({ text: text.slice(last, at) });
    const t = m[0];
    const kind = t.startsWith('"')
      ? /:$/.test(t)
        ? "key"
        : "str"
      : /^(true|false|null)$/.test(t)
        ? "lit"
        : "num";
    out.push({ text: t, kind });
    last = at + t.length;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out;
}

// ---------------------------------------------------------------------------
// History: the last 20 requests in this browser. Keys are never stored.
// ---------------------------------------------------------------------------

export const HISTORY_KEY = "apiTester.history.v1";
export const HISTORY_MAX = 20;

export interface HistoryEntry extends ApiForm {
  id: number;
  at: number;
  status: number | "error" | null;
  ms: number | null;
}

export function loadHistory(storage: Pick<Storage, "getItem"> = localStorage): HistoryEntry[] {
  try {
    const v = JSON.parse(storage.getItem(HISTORY_KEY) ?? "[]");
    return Array.isArray(v) ? v : [];
  } catch {
    return [];
  }
}

export function saveHistory(
  list: HistoryEntry[],
  storage: Pick<Storage, "setItem"> = localStorage,
) {
  try {
    storage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, HISTORY_MAX)));
  } catch {
    /* storage full or blocked */
  }
}

export function timeAgo(ts: number, now = Date.now()): string {
  const s = Math.round((now - ts) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}
