import { ssoLoginUrl } from "@/features/session/api";
import { loginErrorMessage, ssoErrorMessage } from "@/features/session/login-form";
import { EMPTY_SSO, toSsoPayload, validateSso } from "@/features/settings/logic";
import { ApiError } from "@/lib/errors";
import { safeNext } from "@/routes/login";

describe("sso login", () => {
  it("keeps only same-app next targets", () => {
    expect(safeNext("/mcp/consent?client=a#x")).toBe("/mcp/consent?client=a#x");
    for (const bad of [
      "https://evil.test",
      "//evil.test",
      "/\\evil.test",
      "/a\nb",
      undefined,
      "",
    ]) {
      expect(safeNext(bad)).toBe("/");
    }
  });

  it("builds the provider login URL with next and remember", () => {
    expect(ssoLoginUrl("acme", "/settings?tab=sso", true)).toBe(
      "/auth/sso/acme/login?next=%2Fsettings%3Ftab%3Dsso&remember=true",
    );
  });

  it("explains sso_error codes and SSO-only password refusals", () => {
    expect(ssoErrorMessage(undefined)).toBeUndefined();
    expect(ssoErrorMessage("domain_denied")).toMatch(/domain/);
    expect(ssoErrorMessage("<script>")).toMatch(/Single sign-on failed/);
    expect(loginErrorMessage(new ApiError(403, { detail: "SSO_REQUIRED" }))).toMatch(
      /single sign-on/,
    );
    expect(loginErrorMessage(new ApiError(403, { detail: "CSRF" }))).toMatch(/security token/);
  });
});

describe("sso provider form", () => {
  const ok = {
    ...EMPTY_SSO,
    id: "keycloak",
    label: "Company SSO",
    issuer: "https://sso.example.com/realms/acme",
    clientId: "gateway",
  };

  it("validates ids, algs, scopes and tenant templates", () => {
    expect(validateSso(ok, "create")).toEqual({});
    expect(validateSso({ ...ok, id: "Bad Id" }, "create").id).toBeTruthy();
    expect(validateSso({ ...ok, algs: "HS256" }, "create").algs).toBeTruthy();
    expect(validateSso({ ...ok, scopes: "email" }, "create").scopes).toBeTruthy();
    expect(
      validateSso({ ...ok, issuer: "https://login.microsoftonline.com/{tenantid}/v2.0" }, "create")
        .tenants,
    ).toBeTruthy();
    expect(EMPTY_SSO.autoProvision).toBe(false);
    expect(validateSso({ ...ok, autoProvision: true }, "create").domains).toBeTruthy();
    expect(validateSso({ ...ok, autoProvision: true, domains: "acme.test" }, "create")).toEqual({});
    expect(validateSso({ ...ok, autoProvision: true, tenants: "t1" }, "create")).toEqual({});
  });

  it("leaves the secret out when blank and the id out on edit", () => {
    const edit = toSsoPayload({ ...ok, clientSecret: "" }, "edit");
    expect(edit).not.toHaveProperty("client_secret");
    expect(edit).not.toHaveProperty("id");
    const create = toSsoPayload({ ...ok, clientSecret: "s", domains: "a.test, b.test" }, "create");
    expect(create).toMatchObject({
      id: "keycloak",
      client_secret: "s",
      allowed_domains: ["a.test", "b.test"],
    });
  });
});
