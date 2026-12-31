import type { ModelOptionsRaw, ModelServer, TranslationMode } from "./api";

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
  {
    label: "Hyperscalers (native adapters)",
    options: [
      { value: "azure-openai", label: "Azure OpenAI" },
      { value: "bedrock", label: "Amazon Bedrock" },
      { value: "vertex", label: "Google Vertex AI" },
    ],
  },
];

/* ------------------------------------------------------------------ provider catalog */

/** One field of a provider preset, as GET /admin/servers/providers returns it. */
export interface ProviderField {
  name: string;
  label: string;
  /** url: template variable; config: provider_config; secret: provider_secrets (encrypted). */
  target: "url" | "config" | "secret" | "api_key";
  kind: "text" | "password" | "textarea" | "select" | "json-map";
  required: boolean;
  default: string;
  placeholder: string;
  help: string;
  options: string[];
}

export interface ProviderSpec {
  id: string;
  label: string;
  group: string;
  docs_url: string;
  protocol: string;
  backend_type: string;
  base_url: string;
  url_variables: string[];
  fields: ProviderField[];
  models_path: string | null;
  auth_style: string;
  auth_styles: string[];
  model_hints: string[];
  verified: boolean;
  notes: string;
}

export interface ProviderCatalog {
  groups: string[];
  providers: ProviderSpec[];
}

/** Provider fields of a server row (2.7.0). Secrets come back as a JSON object of masked values. */
export interface ServerProviderFields {
  provider_id?: string | null;
  provider_config?: Record<string, unknown> | null;
  provider_secrets?: string | null;
}

export const AUTH_STYLE_LABELS: Record<string, string> = {
  bearer: "API key (Bearer)",
  "x-api-key": "API key (x-api-key header)",
  "api-key": "API key (api-key header)",
  query: "API key (query string)",
  sigv4: "AWS access keys (SigV4)",
  "gcp-sa": "Service account JSON",
  "gcp-metadata": "GCE / GKE metadata server",
  "azure-entra": "Entra ID (client credentials)",
  none: "No auth",
};

/** Presets grouped in catalog order, filtered by a case-insensitive search on label and id. */
export function groupProviders(
  catalog: ProviderCatalog | undefined,
  query: string,
): { label: string; providers: ProviderSpec[] }[] {
  if (!catalog) return [];
  const q = query.trim().toLowerCase();
  const match = (p: ProviderSpec) =>
    !q ||
    p.label.toLowerCase().includes(q) ||
    p.id.includes(q) ||
    p.group.toLowerCase().includes(q);
  return catalog.groups
    .map((g) => ({
      label: g,
      providers: catalog.providers.filter((p) => p.group === g && match(p)),
    }))
    .filter((g) => g.providers.length > 0);
}

/** Fields shown for the chosen auth style (Entra fields only with azure-entra, SA JSON only with gcp-sa...). */
export function visibleProviderFields(
  spec: ProviderSpec,
  authStyle: string,
  config: Record<string, string> = {},
): ProviderField[] {
  return spec.fields.filter((f) => {
    if (["tenant_id", "client_id", "client_secret"].includes(f.name))
      return authStyle === "azure-entra";
    if (f.name === "service_account_json") return authStyle === "gcp-sa";
    if (f.name.startsWith("aws_")) return authStyle === "sigv4";
    if (f.name === "api_version" || f.kind === "json-map") {
      const mode = config.api_mode ?? spec.fields.find((x) => x.name === "api_mode")?.default;
      return mode === "deployment";
    }
    return true;
  });
}

/** Whether the api_key column is used by this auth style. */
export function usesApiKey(authStyle: string): boolean {
  return ["bearer", "x-api-key", "api-key", "query"].includes(authStyle);
}

/** Fill a URL template like https://{resource}.openai.azure.com; "" when a variable is missing. */
export function renderProviderUrl(spec: ProviderSpec, config: Record<string, string>): string {
  let out = spec.base_url;
  for (const v of spec.url_variables) {
    const field = spec.fields.find((f) => f.name === v);
    const val = (config[v] ?? "").trim() || field?.default || "";
    if (!val) return "";
    out = out.replace(`{${v}}`, val);
  }
  return out.replace(/\/+$/, "");
}

export interface DeploymentRow {
  model: string;
  deployment: string;
}

export function deploymentsToMap(rows: DeploymentRow[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const r of rows) {
    const m = r.model.trim();
    const d = r.deployment.trim();
    if (m && d) out[m] = d;
  }
  return out;
}

export function mapToDeployments(map: unknown): DeploymentRow[] {
  if (!map || typeof map !== "object") return [];
  return Object.entries(map as Record<string, unknown>).map(([model, deployment]) => ({
    model,
    deployment: String(deployment ?? ""),
  }));
}

/** Form state after picking a preset: type and defaults from the spec, typed values kept. */
export function applyProvider(
  v: ServerFormValues,
  spec: ProviderSpec | undefined,
): ServerFormValues {
  if (!spec)
    return { ...v, providerId: "", authStyle: "", providerConfig: {}, providerSecrets: {} };
  const config: Record<string, string> = {};
  for (const f of spec.fields) {
    if (f.target === "secret" || f.kind === "json-map") continue;
    config[f.name] = v.providerConfig[f.name] ?? f.default ?? "";
  }
  return {
    ...v,
    providerId: spec.id,
    backendType: spec.backend_type,
    authStyle: spec.auth_styles.includes(v.authStyle) ? v.authStyle : spec.auth_style,
    providerConfig: config,
    providerSecrets: {},
    baseUrl: v.providerId === spec.id ? v.baseUrl : "",
  };
}

function providerPayload(v: ServerFormValues, spec: ProviderSpec | undefined) {
  const config: Record<string, unknown> = {};
  for (const [k, val] of Object.entries(v.providerConfig)) {
    if (val.trim()) config[k] = val.trim();
  }
  if (spec && v.authStyle && v.authStyle !== spec.auth_style) config.auth_style = v.authStyle;
  const deployments = deploymentsToMap(v.deployments);
  if (Object.keys(deployments).length) config.deployments = deployments;
  const secrets: Record<string, string> = {};
  for (const [k, val] of Object.entries(v.providerSecrets)) {
    if (val.trim()) secrets[k] = val.trim();
  }
  return { config, secrets };
}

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

/** One model's options as the form edits them (strings while typing). */
export interface ModelOptionsForm {
  textOnly: boolean;
  maxContext: string;
  contextFallback: string;
}

export const EMPTY_MODEL_OPTIONS: ModelOptionsForm = {
  textOnly: false,
  maxContext: "",
  contextFallback: "",
};

export const MAX_CONTEXT_RANGE = { min: 256, max: 10_000_000 } as const;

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
  /** Provider catalog preset ("" = plain server). */
  providerId: string;
  authStyle: string;
  providerConfig: Record<string, string>;
  /** Secrets typed in this session only; blank means "keep the stored value". */
  providerSecrets: Record<string, string>;
  deployments: DeploymentRow[];
  /** Per-model options keyed by model name (2.7.2). */
  modelOptions: Record<string, ModelOptionsForm>;
}

export type ServerFormErrors = Partial<Record<keyof ServerFormValues, string>> & {
  fields?: Record<string, string>;
};

/** Option values as the gateway stores them: empty entries dropped, numbers parsed. */
export function toModelOptionsPayload(
  opts: Record<string, ModelOptionsForm>,
): Record<string, ModelOptionsRaw> {
  const out: Record<string, ModelOptionsRaw> = {};
  for (const [name, o] of Object.entries(opts)) {
    const entry: ModelOptionsRaw = {};
    if (o.textOnly) entry.text_only = true;
    const ctx = o.maxContext.trim();
    if (ctx) entry.max_context = Number(ctx);
    const fallback = o.contextFallback.trim();
    if (fallback) entry.context_fallback = fallback;
    if (Object.keys(entry).length) out[name] = entry;
  }
  return out;
}

/** Stored options into form state; every stored model keeps its entry, even if not listed. */
export function formModelOptions(
  raw: Record<string, ModelOptionsRaw> | null | undefined,
): Record<string, ModelOptionsForm> {
  const out: Record<string, ModelOptionsForm> = {};
  for (const [name, o] of Object.entries(raw ?? {})) {
    out[name] = {
      textOnly: o?.text_only === true,
      maxContext: o?.max_context != null ? String(o.max_context) : "",
      contextFallback: o?.context_fallback ?? "",
    };
  }
  return out;
}

/** Same rules the gateway enforces; the first problem found is returned, or null. */
export function modelOptionsError(opts: Record<string, ModelOptionsForm>): string | null {
  const { min, max } = MAX_CONTEXT_RANGE;
  for (const [name, o] of Object.entries(opts)) {
    const ctx = o.maxContext.trim();
    if (ctx) {
      const n = Number(ctx);
      if (!Number.isInteger(n) || n < min || n > max)
        return `Max context for ${name} must be a whole number from ${min} to ${max.toLocaleString("en-US")}.`;
    }
    if (o.contextFallback.trim() === name) return `${name} cannot fall back to itself.`;
  }
  return null;
}

export function validateServerForm(
  v: ServerFormValues,
  mode: "create" | "edit",
  spec?: ProviderSpec,
): ServerFormErrors {
  const errors: ServerFormErrors = {};
  if (mode === "create" && !v.name.trim()) errors.name = "Enter a name for this server.";
  if (mode === "create" && v.name.trim().length > 128)
    errors.name = "Keep the name under 128 characters.";
  const optionsError = modelOptionsError(v.modelOptions);
  if (optionsError) errors.modelOptions = optionsError;
  if (spec) {
    const fields: Record<string, string> = {};
    for (const f of visibleProviderFields(spec, v.authStyle || spec.auth_style, v.providerConfig)) {
      if (!f.required || f.target === "secret") continue;
      if (!(v.providerConfig[f.name] ?? "").trim() && !f.default)
        fields[f.name] = `Enter ${f.label}.`;
    }
    if (Object.keys(fields).length) errors.fields = fields;
    return errors;
  }
  if (!normalizeBaseUrl(v.baseUrl))
    errors.baseUrl = "Enter the base URL, for example http://gpu-01:8000.";
  return errors;
}

/** Create body. Blank optional fields are left out so the server applies its defaults. */
export function toCreatePayload(v: ServerFormValues, spec?: ProviderSpec) {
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
  const modelOptions = toModelOptionsPayload(v.modelOptions);
  if (Object.keys(modelOptions).length) body.model_options = modelOptions;
  if (v.providerId) {
    const { config, secrets } = providerPayload(v, spec);
    body.provider_id = v.providerId;
    body.provider_config = config;
    if (Object.keys(secrets).length) body.provider_secrets = secrets;
    // A blank URL lets the gateway render the preset's template.
    body.base_url = v.baseUrl.trim() ? normalizeBaseUrl(v.baseUrl) : "";
  }
  return body;
}

/**
 * Edit body. A blank key is omitted (keeps the stored key). Blank engine URLs are
 * sent as null so the server clears them.
 */
export function toUpdatePayload(v: ServerFormValues, spec?: ProviderSpec, hadProvider = false) {
  const body: Record<string, unknown> = {
    backend_type: v.backendType,
    base_url: normalizeBaseUrl(v.baseUrl),
    translation_mode: v.translationMode,
    normalize_thinking: v.normalizeThinking,
    metrics_url: v.metricsUrl.trim() || null,
    dashboard_url: v.dashboardUrl.trim() || null,
    allowed_endpoints: parseEndpoints(v.allowedEndpoints),
    // Sent whole so that removing a model's last option clears it on the server.
    model_options: toModelOptionsPayload(v.modelOptions),
  };
  if (v.apiKey.trim()) body.api_key = v.apiKey.trim();
  if (v.providerId) {
    const { config, secrets } = providerPayload(v, spec);
    body.provider_id = v.providerId;
    body.provider_config = config;
    // Only typed secrets are sent; the gateway keeps every other stored value.
    if (Object.keys(secrets).length) body.provider_secrets = secrets;
  } else if (hadProvider) {
    // Absent keys mean "unchanged", so removing the preset has to be said.
    body.provider_id = null;
    body.provider_config = {};
  }
  return body;
}

export function formFromServer(s: ModelServer & ServerProviderFields): ServerFormValues {
  const cfg = s.provider_config ?? {};
  const providerConfig: Record<string, string> = {};
  for (const [k, val] of Object.entries(cfg)) {
    if (k !== "deployments" && k !== "auth_style" && val != null) providerConfig[k] = String(val);
  }
  return {
    providerId: s.provider_id ?? "",
    authStyle: typeof cfg.auth_style === "string" ? cfg.auth_style : "",
    providerConfig,
    providerSecrets: {},
    deployments: mapToDeployments(cfg.deployments),
    name: s.name,
    backendType: s.backend_type,
    baseUrl: s.base_url,
    apiKey: "",
    metricsUrl: s.metrics_url ?? "",
    dashboardUrl: s.dashboard_url ?? "",
    translationMode: s.translation_mode,
    normalizeThinking: s.normalize_thinking,
    allowedEndpoints: s.allowed_endpoints.join("\n"),
    modelOptions: formModelOptions(s.model_options),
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
  providerId: "",
  authStyle: "",
  providerConfig: {},
  providerSecrets: {},
  deployments: [],
  modelOptions: {},
};

/** Names of the secrets stored for a server (values are always masked). */
export function storedSecretNames(s?: ServerProviderFields): string[] {
  if (!s?.provider_secrets) return [];
  try {
    return Object.keys(JSON.parse(s.provider_secrets) as Record<string, unknown>);
  } catch {
    return [];
  }
}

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
