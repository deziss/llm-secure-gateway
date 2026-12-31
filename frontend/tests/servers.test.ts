import {
  circuitView,
  EMPTY_FORM,
  normalizeBaseUrl,
  parseEndpoints,
  toCreatePayload,
  toUpdatePayload,
  validateServerForm,
} from "@/features/servers/logic";

test("base URL gets http:// when missing and loses trailing slashes", () => {
  expect(normalizeBaseUrl(" gpu-01:8000/ ")).toBe("http://gpu-01:8000");
  expect(normalizeBaseUrl("https://api.example.com//")).toBe("https://api.example.com");
  expect(normalizeBaseUrl("   ")).toBe("");
});

test("no endpoints typed means every endpoint", () => {
  expect(parseEndpoints("")).toEqual(["*"]);
  expect(parseEndpoints(" /v1/chat \n\n /v1/models ")).toEqual(["/v1/chat", "/v1/models"]);
});

test("create payload leaves blank optional fields out", () => {
  const body = toCreatePayload({
    ...EMPTY_FORM,
    name: " gpu-a ",
    baseUrl: "gpu-a:8000",
    apiKey: "",
  });
  expect(body).toMatchObject({
    name: "gpu-a",
    base_url: "http://gpu-a:8000",
    allowed_endpoints: ["*"],
    models: [],
  });
  expect(body).not.toHaveProperty("api_key");
  expect(body).not.toHaveProperty("metrics_url");
  expect(body).not.toHaveProperty("dashboard_url");
});

test("edit payload keeps the stored key when blank, clears engine URLs when empty, and sends backend_type", () => {
  const body = toUpdatePayload({
    ...EMPTY_FORM,
    name: "gpu-a",
    backendType: "vllm",
    baseUrl: "http://gpu-a:8000/",
    apiKey: "",
    metricsUrl: "  ",
    dashboardUrl: "",
    allowedEndpoints: "*",
  });
  expect(body).not.toHaveProperty("api_key");
  expect(body.backend_type).toBe("vllm");
  expect(body.metrics_url).toBeNull();
  expect(body.dashboard_url).toBeNull();
  expect(body.base_url).toBe("http://gpu-a:8000");
});

test("edit payload sends a new key when one is typed", () => {
  const body = toUpdatePayload({ ...EMPTY_FORM, baseUrl: "x:1", apiKey: " sk-new " });
  expect(body.api_key).toBe("sk-new");
});

test("create needs a name and a base URL", () => {
  expect(validateServerForm(EMPTY_FORM, "create")).toEqual({
    name: "Enter a name for this server.",
    baseUrl: "Enter the base URL, for example http://gpu-01:8000.",
  });
  expect(validateServerForm({ ...EMPTY_FORM, name: "a", baseUrl: "h:1" }, "create")).toEqual({});
});

test("edit does not ask for a name", () => {
  expect(validateServerForm({ ...EMPTY_FORM, baseUrl: "h:1" }, "edit")).toEqual({});
});

test("circuit states read as words", () => {
  expect(circuitView("closed")).toEqual({ tone: "ok", label: "Closed" });
  expect(circuitView("open")).toEqual({ tone: "down", label: "Open" });
  expect(circuitView("half_open")).toEqual({ tone: "warn", label: "Half-open" });
  expect(circuitView("weird").tone).toBe("unknown");
});

/* ------------------------------------------------------------------ provider catalog (2.7.0) */
import {
  applyProvider,
  deploymentsToMap,
  formFromServer,
  groupProviders,
  mapToDeployments,
  type ProviderCatalog,
  type ProviderSpec,
  renderProviderUrl,
  storedSecretNames,
  visibleProviderFields,
} from "@/features/servers/logic";

const field = (name: string, target: string, extra: Record<string, unknown> = {}) => ({
  name,
  label: name,
  target,
  kind: "text",
  required: false,
  default: "",
  placeholder: "",
  help: "",
  options: [],
  ...extra,
});

const AZURE = {
  id: "azure-openai",
  label: "Azure OpenAI",
  group: "Hyperscalers",
  docs_url: "https://learn.microsoft.com",
  protocol: "azure-openai",
  backend_type: "azure-openai",
  base_url: "https://{resource}.openai.azure.com",
  url_variables: ["resource"],
  fields: [
    field("resource", "url", { required: true }),
    field("api_mode", "config", { kind: "select", default: "v1", options: ["v1", "deployment"] }),
    field("api_version", "config", { default: "2024-10-21" }),
    field("deployments", "config", { kind: "json-map" }),
    field("tenant_id", "config"),
    field("client_secret", "secret", { kind: "password" }),
  ],
  models_path: "/models",
  auth_style: "api-key",
  auth_styles: ["api-key", "azure-entra"],
  model_hints: [],
  verified: true,
  notes: "",
} as ProviderSpec;

const MISTRAL = {
  ...AZURE,
  id: "mistral",
  label: "Mistral AI",
  group: "Cloud APIs",
  protocol: "openai",
  backend_type: "custom",
  base_url: "https://api.mistral.ai/v1",
  url_variables: [],
  fields: [],
  auth_style: "bearer",
  auth_styles: ["bearer"],
} as ProviderSpec;

const CATALOG: ProviderCatalog = {
  groups: ["Cloud APIs", "Hyperscalers"],
  providers: [AZURE, MISTRAL],
};

test("provider picker groups and searches presets", () => {
  expect(groupProviders(CATALOG, "").map((g) => g.label)).toEqual(["Cloud APIs", "Hyperscalers"]);
  expect(groupProviders(CATALOG, "azu")).toEqual([{ label: "Hyperscalers", providers: [AZURE] }]);
  expect(groupProviders(CATALOG, "nothing")).toEqual([]);
  expect(groupProviders(undefined, "")).toEqual([]);
});

test("URL templates render only when every variable is set", () => {
  expect(renderProviderUrl(AZURE, {})).toBe("");
  expect(renderProviderUrl(AZURE, { resource: "acme" })).toBe("https://acme.openai.azure.com");
  expect(renderProviderUrl(MISTRAL, {})).toBe("https://api.mistral.ai/v1");
});

test("fields follow the auth style and API mode", () => {
  const names = (style: string, cfg: Record<string, string> = {}) =>
    visibleProviderFields(AZURE, style, cfg).map((f) => f.name);
  expect(names("api-key")).toEqual(["resource", "api_mode"]);
  expect(names("azure-entra", { api_mode: "deployment" })).toEqual([
    "resource",
    "api_mode",
    "api_version",
    "deployments",
    "tenant_id",
    "client_secret",
  ]);
});

test("picking a preset sets the type and defaults; payload carries provider fields", () => {
  const v = applyProvider({ ...EMPTY_FORM, name: "az" }, AZURE);
  expect(v.backendType).toBe("azure-openai");
  expect(v.authStyle).toBe("api-key");
  expect(v.providerConfig.api_mode).toBe("v1");
  expect(validateServerForm(v, "create", AZURE).fields).toEqual({ resource: "Enter resource." });

  const filled = {
    ...v,
    authStyle: "azure-entra",
    providerConfig: { ...v.providerConfig, resource: "acme", api_mode: "deployment" },
    providerSecrets: { client_secret: " s3cret ", tenant_id: "" },
    deployments: [
      { model: "gpt-4o", deployment: "prod" },
      { model: " ", deployment: "x" },
    ],
  };
  expect(validateServerForm(filled, "create", AZURE)).toEqual({});
  const body = toCreatePayload(filled, AZURE);
  expect(body).toMatchObject({
    provider_id: "azure-openai",
    backend_type: "azure-openai",
    base_url: "",
    provider_secrets: { client_secret: "s3cret" },
  });
  expect(body.provider_config).toMatchObject({
    resource: "acme",
    api_mode: "deployment",
    auth_style: "azure-entra",
    deployments: { "gpt-4o": "prod" },
  });

  const upd = toUpdatePayload({ ...filled, providerSecrets: {} }, AZURE);
  expect(upd).not.toHaveProperty("provider_secrets");
  expect(applyProvider(filled, undefined).providerId).toBe("");
});

test("deployment map round-trips and stored secret names are read from the masked JSON", () => {
  expect(deploymentsToMap(mapToDeployments({ a: "b" }))).toEqual({ a: "b" });
  expect(mapToDeployments(null)).toEqual([]);
  expect(storedSecretNames({ provider_secrets: '{"aws_secret_access_key":"********"}' })).toEqual([
    "aws_secret_access_key",
  ]);
  expect(storedSecretNames({ provider_secrets: "not json" })).toEqual([]);
  const form = formFromServer({
    name: "bed",
    base_url: "https://x",
    backend_type: "bedrock",
    server_type: "bedrock",
    api_key: null,
    models: [],
    fallback_urls: [],
    allowed_endpoints: ["*"],
    translation_mode: "none",
    normalize_thinking: false,
    weight: 100,
    gpu_host: null,
    gpu_indices: null,
    metrics_url: null,
    dashboard_url: null,
    created_at: "",
    updated_at: null,
    provider_id: "bedrock",
    provider_config: { region: "eu-west-1", auth_style: "bearer", deployments: { m: "d" } },
  });
  expect(form.providerId).toBe("bedrock");
  expect(form.authStyle).toBe("bearer");
  expect(form.providerConfig).toEqual({ region: "eu-west-1" });
  expect(form.deployments).toEqual([{ model: "m", deployment: "d" }]);
});

test("removing the provider preset is sent; a server without one is left alone", () => {
  const form = { ...EMPTY_FORM, name: "a", baseUrl: "a:1" };
  expect(toUpdatePayload(form, undefined, true)).toMatchObject({
    provider_id: null,
    provider_config: {},
  });
  expect(toUpdatePayload(form)).not.toHaveProperty("provider_id");
});
