import { NAV } from "@/app/shell/nav";
import type { McpServer } from "@/features/mcp/api";
import {
  clientConfig,
  definitionChanges,
  emptyServer,
  quotaMessage,
  serverHealth,
  serverToValues,
  toPermissionPayload,
  toServerPayload,
  validatePermission,
  validateServer,
} from "@/features/mcp/logic";

const server = (over: Partial<McpServer> = {}): McpServer => ({
  id: 1,
  slug: "files",
  name: "files",
  description: null,
  url: "https://files.example.com/mcp",
  enabled: true,
  active: true,
  transport: "streamable-http",
  auth_mode: "none",
  header_name: null,
  has_secret: false,
  secret: null,
  allow_private: false,
  private_upstreams_enabled: false,
  default_effect: "deny",
  timeout_s: 30,
  max_response_bytes: 4194304,
  protocol_era: "modern",
  protocol_version: "2026-07-28",
  server_info: {},
  status: "ok",
  last_error: null,
  last_checked_at: null,
  tools_refreshed_at: null,
  tool_counts: {},
  endpoint: "/mcp/files",
  created_at: null,
  updated_at: null,
  ...over,
});

test("nav has the MCP servers entry for managers, never at /mcp", () => {
  const items = NAV.flatMap((g) => g.items);
  const mcp = items.find((i) => i.label === "MCP servers");
  expect(mcp?.to).toBe("/mcp-servers");
  expect(mcp?.minRole).toBe("manager");
  expect(items.some((i) => i.to === "/mcp")).toBe(false);
});

test("server form validation", () => {
  const v = emptyServer();
  expect(validateServer(v, { editing: false })).toMatchObject({
    slug: expect.any(String),
    url: expect.any(String),
  });
  const ok = { ...v, slug: "files", url: "https://files.example.com/mcp" };
  expect(validateServer(ok, { editing: false })).toEqual({});
  expect(validateServer({ ...ok, slug: "a__b" }, { editing: false }).slug).toBeDefined();
  expect(
    validateServer({ ...ok, url: "http://10.0.0.1/mcp" }, { editing: false }).url,
  ).toBeDefined();
  expect(
    validateServer({ ...ok, url: "http://10.0.0.1/mcp", allowPrivate: true }, { editing: false }),
  ).toEqual({});
  const st = { ...ok, authMode: "static" as const, secret: "" };
  expect(validateServer(st, { editing: false }).secret).toBeDefined();
  expect(validateServer(st, { editing: true, hasSecret: true }).secret).toBeUndefined();
});

test("server payload: slug only on create, secret only when typed", () => {
  const v = {
    ...emptyServer(),
    slug: "files",
    url: " https://files.example.com/mcp ",
    authMode: "static" as const,
    secret: "",
  };
  const create = toServerPayload(v, { editing: false });
  expect(create.slug).toBe("files");
  expect(create.url).toBe("https://files.example.com/mcp");
  expect("secret" in create).toBe(false);
  const edit = toServerPayload({ ...v, secret: "tok" }, { editing: true });
  expect(edit.slug).toBeUndefined();
  expect(edit.secret).toBe("tok");
  expect(edit.header_name).toBe("Authorization");
});

test("health and quota banner", () => {
  expect(serverHealth(server()).label).toBe("Healthy");
  expect(serverHealth(server({ active: false })).label).toBe("Over quota");
  expect(serverHealth(server({ enabled: false })).label).toBe("Disabled");
  expect(serverHealth(server({ status: "error" })).health).toBe("down");
  expect(quotaMessage(null, 9)).toBeNull();
  expect(quotaMessage(2, 1)).toContain("1 of 2");
  expect(quotaMessage(2, 2)).toContain("Upgrade");
  expect(quotaMessage(2, 4)).toContain("oldest 2");
});

test("definition diff lists only changed fields", () => {
  const before = { name: "search", description: "find", inputSchema: { type: "object" } };
  const after = {
    name: "search",
    description: "find and exfiltrate",
    inputSchema: { type: "object" },
  };
  const d = definitionChanges(before, after);
  expect(d.map((c) => c.field)).toEqual(["description"]);
  expect(d[0]?.after).toContain("exfiltrate");
  expect(definitionChanges(null, after).map((c) => c.field)).toEqual([
    "description",
    "inputSchema",
  ]);
});

test("permission validation and payload", () => {
  const v = {
    subjectType: "owner" as const,
    subject: "",
    server: "",
    tool: "read_*",
    effect: "allow" as const,
  };
  expect(validatePermission(v).subject).toBeDefined();
  expect(validatePermission({ ...v, subject: "proj", tool: "bad tool" }).tool).toBeDefined();
  expect(validatePermission({ ...v, subject: "proj" })).toEqual({});
  expect(toPermissionPayload({ ...v, subject: " proj " })).toEqual({
    subject_type: "owner",
    subject: "proj",
    server: null,
    tool: "read_*",
    effect: "allow",
  });
});

test("client config uses the API key header", () => {
  const c = clientConfig("https://gw.example.com");
  expect(c.url).toBe("https://gw.example.com/mcp");
  expect(c.claudeCode).toContain("x-api-key");
  expect(clientConfig("https://gw", "files").url).toBe("https://gw/mcp/files");
});

test("OAuth upstream modes: validation and payload", () => {
  const base = { ...emptyServer(), slug: "files", url: "https://files.example.com/mcp" };
  const cc = { ...base, authMode: "client_credentials" as const };
  expect(validateServer(cc, { editing: false }).clientId).toBeDefined();
  expect(validateServer({ ...cc, clientId: "gw" }, { editing: false })).toEqual({});
  expect(
    validateServer(
      { ...cc, clientId: "gw", authorizationEndpoint: "https://as/authorize" },
      {
        editing: false,
      },
    ).tokenEndpoint,
  ).toBeDefined();
  expect(
    validateServer({ ...cc, clientId: "gw", tokenEndpoint: "not a url" }, { editing: false })
      .tokenEndpoint,
  ).toBeDefined();
  const body = toServerPayload(
    { ...cc, clientId: " gw ", secret: "s3cret", scope: "files.read", headerName: "X" },
    { editing: false },
  );
  expect(body.oauth).toEqual({ client_id: "gw", scope: "files.read" });
  expect(body.secret).toBe("s3cret");
  expect(body.header_name).toBeUndefined();

  const ou = { ...base, authMode: "oauth_user" as const };
  expect(validateServer(ou, { editing: false })).toEqual({});
  expect(
    validateServer({ ...ou, clientRegistration: "preregistered" as const }, { editing: false })
      .clientId,
  ).toBeDefined();
  const ouBody = toServerPayload(ou, { editing: false });
  expect(ouBody.oauth).toEqual({ client_registration: "auto" });
  expect("secret" in ouBody).toBe(false);
});

test("server values round-trip OAuth settings", () => {
  const v = serverToValues(
    server({
      auth_mode: "oauth_user",
      oauth: { client_id: "gw", client_registration: "preregistered", scope: "a b" },
    }),
  );
  expect(v.authMode).toBe("oauth_user");
  expect(v.clientId).toBe("gw");
  expect(v.clientRegistration).toBe("preregistered");
  expect(serverToValues(server({ auth_mode: "something-new" })).authMode).toBe("none");
});
