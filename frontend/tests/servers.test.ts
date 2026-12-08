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
