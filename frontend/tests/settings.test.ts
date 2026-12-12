import type { Role } from "@/features/session/api";
import {
  BUILTIN_RULES,
  clampExpiryDays,
  EMPTY_BOT,
  parseBool,
  parseScopeRules,
  serializeScopeRules,
  toBotPayload,
  validateScopeRule,
  validateWebhookUrl,
  visibleTabs,
} from "@/features/settings/logic";

test("settings store booleans as strings", () => {
  expect(parseBool("true")).toBe(true);
  expect(parseBool("TRUE")).toBe(true);
  expect(parseBool("false")).toBe(false);
  expect(parseBool(undefined)).toBe(false);
});

test("key rotation days clamp to 0..365 whole numbers", () => {
  expect(clampExpiryDays("-4")).toBe(0);
  expect(clampExpiryDays("400")).toBe(365);
  expect(clampExpiryDays("30.9")).toBe(30);
  expect(clampExpiryDays("abc")).toBe(0);
});

test("webhook must be empty or an http(s) URL", () => {
  expect(validateWebhookUrl("")).toBeNull();
  expect(validateWebhookUrl("https://hooks.example.com/a")).toBeNull();
  expect(validateWebhookUrl("ftp://x")).not.toBeNull();
  expect(validateWebhookUrl("not a url")).not.toBeNull();
});

test("scope rules round-trip, and malformed stored JSON reads as no custom rules", () => {
  const rules: [string, string][] = [["/v2/x", "llm:chat"]];
  expect(parseScopeRules(serializeScopeRules(rules))).toEqual(rules);
  expect(serializeScopeRules([])).toBe("");
  expect(parseScopeRules("{not json")).toEqual([]);
  expect(parseScopeRules('[["/a"], "x", ["/b","llm:read"]]')).toEqual([["/b", "llm:read"]]);
});

test("scope rule needs a slash prefix and a scope", () => {
  expect(validateScopeRule("", "")).toEqual({
    prefix: "Enter an endpoint prefix, for example /v1/custom.",
    scope: "Choose the scope a key needs for this prefix.",
  });
  expect(validateScopeRule("v1/x", "llm:chat").prefix).toBe("The prefix must start with /.");
  expect(validateScopeRule("/v1/x", "llm:chat")).toEqual({});
});

test("built-in defaults cover the legacy table", () => {
  expect(BUILTIN_RULES).toHaveLength(9);
  expect(BUILTIN_RULES[0]).toEqual(["/api/chat", "llm:chat"]);
});

test("managers see only the tabs they can use; admins see all", () => {
  const manager: Role = "manager";
  expect(visibleTabs(manager)).toEqual(["general", "access", "bots"]);
  expect(visibleTabs("admin")).toEqual([
    "general",
    "access",
    "sso",
    "routing",
    "caching",
    "compliance",
    "scope",
    "license",
    "bots",
  ]);
  expect(visibleTabs("developer")).toEqual([]);
});

test("bot payload omits a blank token on edit and trims the name", () => {
  const body = toBotPayload({ ...EMPTY_BOT, name: " alerts ", backendName: "gpu-a", token: "" });
  expect(body).not.toHaveProperty("token");
  expect(body.name).toBe("alerts");
  expect(body.history_limit).toBe(10);
  expect(toBotPayload({ ...EMPTY_BOT, backendName: "x", token: " t " })).toHaveProperty(
    "token",
    "t",
  );
});
