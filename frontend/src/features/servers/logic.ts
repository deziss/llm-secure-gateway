import type { ModelServer, TranslationMode } from "./api";

export interface ServerTypeOption {
  value: string;
  label: string;
}

/** Same options and grouping as the legacy form (backends.html). */
export const SERVER_TYPE_GROUPS: { label: string; options: ServerTypeOption[] }[] = [
  { label: "Local", options: [{ value: "ollama", label: "Ollama" }] },
  {
    label: "Self-hosted engines",
    options: [
      { value: "vllm", label: "vLLM" },
      { value: "llamacpp", label: "llama.cpp" },
      { value: "ray-serve", label: "Ray Serve / Ray Serve LLM" },
      { value: "sglang", label: "SGLang" },
      { value: "tgi", label: "Hugging Face TGI" },
      { value: "triton", label: "NVIDIA Triton / TensorRT-LLM" },
      { value: "lmdeploy", label: "LMDeploy" },
      { value: "nim", label: "NVIDIA NIM" },
      { value: "kserve", label: "KServe" },
      { value: "xinference", label: "Xinference" },
      { value: "localai", label: "LocalAI" },
      { value: "custom", label: "Other OpenAI-compatible" },
    ],
  },
  {
    label: "Cloud APIs",
    options: [
      { value: "openai", label: "OpenAI" },
      { value: "groq", label: "Groq" },
      { value: "anthropic", label: "Anthropic" },
      { value: "google", label: "Google Gemini" },
    ],
  },
];

const ALL_TYPES = SERVER_TYPE_GROUPS.flatMap((g) => g.options);

export const serverTypeLabel = (value: string) =>
  ALL_TYPES.find((o) => o.value === value)?.label ?? value;

export const TRANSLATION_OPTIONS: { value: TranslationMode; label: string }[] = [
  { value: "none", label: "None (pass-through)" },
  { value: "anthropic_to_openai", label: "Anthropic to OpenAI" },
  { value: "openai_to_anthropic", label: "OpenAI to Anthropic" },
];

/** Blank -> "", bare host -> http://host, trailing slashes dropped. Mirrors the legacy form and the API. */
export function normalizeBaseUrl(value: string): string {
  let v = value.trim();
  if (!v) return "";
  if (!/^https?:\/\//i.test(v)) v = `http://${v}`;
  return v.replace(/\/+$/, "");
}

/** One endpoint per line; nothing means "*" (every endpoint). */
export function parseEndpoints(text: string): string[] {
  const list = text
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
  return list.length ? list : ["*"];
}

export interface ServerFormValues {
  name: string;
  backendType: string;
  baseUrl: string;
  apiKey: string;
  metricsUrl: string;
  dashboardUrl: string;
  translationMode: TranslationMode;
  normalizeThinking: boolean;
  allowedEndpoints: string;
}

export type ServerFormErrors = Partial<Record<keyof ServerFormValues, string>>;

export function validateServerForm(v: ServerFormValues, mode: "create" | "edit"): ServerFormErrors {
  const errors: ServerFormErrors = {};
  if (mode === "create" && !v.name.trim()) errors.name = "Enter a name for this server.";
  if (mode === "create" && v.name.trim().length > 128)
    errors.name = "Keep the name under 128 characters.";
  if (!normalizeBaseUrl(v.baseUrl))
    errors.baseUrl = "Enter the base URL, for example http://gpu-01:8000.";
  return errors;
}

/** Create body. Blank optional fields are left out so the server applies its defaults. */
export function toCreatePayload(v: ServerFormValues) {
  const body: Record<string, unknown> = {
    name: v.name.trim(),
    backend_type: v.backendType,
    base_url: normalizeBaseUrl(v.baseUrl),
    models: [],
    allowed_endpoints: ["*"],
    normalize_thinking: v.normalizeThinking,
    translation_mode: v.translationMode,
  };
  if (v.metricsUrl.trim()) body.metrics_url = v.metricsUrl.trim();
  if (v.dashboardUrl.trim()) body.dashboard_url = v.dashboardUrl.trim();
  if (v.apiKey.trim()) body.api_key = v.apiKey.trim();
  return body;
}

/**
 * Edit body. A blank key is omitted (keeps the stored key). Blank engine URLs are
 * sent as null so the server clears them.
 */
export function toUpdatePayload(v: ServerFormValues) {
  const body: Record<string, unknown> = {
    backend_type: v.backendType,
    base_url: normalizeBaseUrl(v.baseUrl),
    translation_mode: v.translationMode,
    normalize_thinking: v.normalizeThinking,
    metrics_url: v.metricsUrl.trim() || null,
    dashboard_url: v.dashboardUrl.trim() || null,
    allowed_endpoints: parseEndpoints(v.allowedEndpoints),
  };
  if (v.apiKey.trim()) body.api_key = v.apiKey.trim();
  return body;
}

export function formFromServer(s: ModelServer): ServerFormValues {
  return {
    name: s.name,
    backendType: s.backend_type,
    baseUrl: s.base_url,
    apiKey: "",
    metricsUrl: s.metrics_url ?? "",
    dashboardUrl: s.dashboard_url ?? "",
    translationMode: s.translation_mode,
    normalizeThinking: s.normalize_thinking,
    allowedEndpoints: s.allowed_endpoints.join("\n"),
  };
}

export const EMPTY_FORM: ServerFormValues = {
  name: "",
  backendType: "ollama",
  baseUrl: "",
  apiKey: "",
  metricsUrl: "",
  dashboardUrl: "",
  translationMode: "none",
  normalizeThinking: false,
  allowedEndpoints: "*",
};

export type HealthTone = "ok" | "warn" | "down" | "idle" | "unknown";

/** Circuit breaker state, in the words the fleet board uses. */
export function circuitView(state: string): { tone: HealthTone; label: string } {
  switch (state) {
    case "closed":
      return { tone: "ok", label: "Closed" };
    case "open":
      return { tone: "down", label: "Open" };
    case "half_open":
      return { tone: "warn", label: "Half-open" };
    case "idle":
      return { tone: "idle", label: "Idle" };
    default:
      return { tone: "unknown", label: state || "Unknown" };
  }
}
