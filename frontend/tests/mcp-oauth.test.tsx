import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NAV } from "@/app/shell/nav";
import { ConsentPage } from "@/features/mcp/consent-page";
import type { ConsentDetails } from "@/features/mcp/oauth-api";
import {
  canApprove,
  clientKindLabel,
  clientTrust,
  defaultProject,
  loginRedirectFor,
  parseRedirectUris,
  resourceLabel,
  safeAuthorizeUrl,
  safeClientRedirect,
  scopeDescription,
  upstreamResult,
  validRid,
} from "@/features/mcp/oauth-logic";
import { safeNext } from "@/routes/login";

const RID = "Zk3v0Q9b7mT1x_8yH-2cR4pL6sN5wJ0aE3uV7iO1kD8";

const details = (over: Partial<ConsentDetails> = {}): ConsentDetails => ({
  client: {
    client_id: "https://agent.example.com/client.json",
    name: "Example Agent",
    domain: "agent.example.com",
    kind: "cimd",
    trusted: false,
    client_uri: null,
    redirect_uri: "http://127.0.0.1:5555/callback",
    redirect_host: "127.0.0.1",
  },
  scopes: ["mcp:tools"],
  resource: "https://gw.example.com/mcp",
  resource_path: "/mcp",
  projects: [{ id: "proj-a", name: "Project A" }],
  previously_approved: false,
  user: { email: "dev@example.com" },
  ...over,
});

describe("consent logic", () => {
  it("accepts only opaque request ids", () => {
    expect(validRid(RID)).toBe(true);
    expect(validRid("short")).toBe(false);
    expect(validRid("../../admin")).toBe(false);
    expect(validRid(undefined)).toBe(false);
  });

  it("sends anonymous users to login and back to the same request", () => {
    const r = loginRedirectFor(RID);
    expect(r.to).toBe("/login");
    expect(r.search.next).toBe(`/oauth/consent?rid=${RID}`);
    // The login page keeps the query string of a same-app target.
    expect(safeNext(r.search.next)).toBe(r.search.next);
  });

  it("never navigates to script or remote-http redirect targets", () => {
    expect(safeClientRedirect("javascript:alert(1)")).toBeNull();
    expect(safeClientRedirect("data:text/html,hi")).toBeNull();
    expect(safeClientRedirect("http://evil.example.com/cb?code=x")).toBeNull();
    expect(safeClientRedirect("not a url")).toBeNull();
    expect(safeClientRedirect("http://127.0.0.1:5555/callback?code=x&state=s")).toBe(
      "http://127.0.0.1:5555/callback?code=x&state=s",
    );
    expect(safeClientRedirect("https://claude.ai/api/mcp/auth_callback?code=x")).toContain(
      "https://claude.ai/",
    );
    expect(safeClientRedirect("cursor://anysphere.cursor-retrieval/oauth?code=x")).toContain(
      "cursor://",
    );
  });

  it("warns about unverified clients and names their domain", () => {
    const t = clientTrust({ trusted: false, kind: "cimd", domain: "agent.example.com" });
    expect(t.tone).toBe("warn");
    expect(t.warning).toContain("agent.example.com");
    expect(clientTrust({ trusted: true, kind: "cimd", domain: "x" }).warning).toBeNull();
  });

  it("requires a project the user belongs to", () => {
    const d = details({
      projects: [
        { id: "a", name: "A" },
        { id: "b", name: "B" },
      ],
    });
    expect(defaultProject(d.projects)).toBe("");
    expect(defaultProject(details().projects)).toBe("proj-a");
    expect(canApprove(d, "")).toBe(false);
    expect(canApprove(d, "other")).toBe(false);
    expect(canApprove(d, "b")).toBe(true);
  });

  it("labels scopes, resources and client kinds", () => {
    expect(scopeDescription("mcp:tools")).toMatch(/tools/);
    expect(scopeDescription("x:y")).toBe("x:y");
    expect(resourceLabel("/mcp")).toMatch(/All MCP servers/);
    expect(resourceLabel("/mcp/files")).toBe('MCP server "files"');
    expect(clientKindLabel("cimd")).toBe("Metadata URL");
  });

  it("validates redirect URIs for pre-registered clients", () => {
    expect(parseRedirectUris("").error).toBeTruthy();
    expect(parseRedirectUris("javascript:alert(1)").error).toMatch(/Scheme/);
    expect(parseRedirectUris("http://example.com/cb").error).toMatch(/127.0.0.1/);
    expect(parseRedirectUris("https://a.example.com/cb#x").error).toMatch(/fragment/);
    const ok = parseRedirectUris("http://127.0.0.1/cb\nhttps://a.example.com/cb, cursor://x/y");
    expect(ok.error).toBeNull();
    expect(ok.uris).toHaveLength(3);
  });

  it("adds MCP clients (manager) and Connected apps (everyone) to the nav", () => {
    const items = NAV.flatMap((g) => g.items);
    expect(items.find((i) => i.to === "/mcp-clients")?.minRole).toBe("manager");
    const apps = items.find((i) => i.to === "/connected-apps");
    expect(apps).toBeDefined();
    expect(apps?.minRole).toBeUndefined();
  });
});

describe("ConsentPage", () => {
  const assign = vi.fn();
  let posted: unknown[] = [];

  beforeEach(() => {
    posted = [];
    assign.mockReset();
    Object.defineProperty(window, "location", {
      configurable: true,
      value: { ...window.location, assign, origin: "http://localhost" },
    });
  });

  function mockFetch(d: ConsentDetails, redirectTo: string) {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          posted.push(JSON.parse(String(init.body)));
          return new Response(JSON.stringify({ redirect_to: redirectTo }), {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        }
        expect(url).toBe(`/auth/mcp/consent?rid=${RID}`);
        return new Response(JSON.stringify(d), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
    );
  }

  const renderPage = () =>
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ConsentPage rid={RID} />
      </QueryClientProvider>,
    );

  afterEach(() => vi.unstubAllGlobals());

  it("shows the client prominently with the unverified warning, then approves", async () => {
    mockFetch(details(), "http://127.0.0.1:5555/callback?code=abc&state=s&iss=x");
    renderPage();
    expect(await screen.findByRole("heading", { name: "Example Agent" })).toBeInTheDocument();
    expect(screen.getByText("agent.example.com")).toBeInTheDocument();
    expect(screen.getByText("Unverified app")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/not verified/);
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(assign).toHaveBeenCalledOnce());
    expect(assign).toHaveBeenCalledWith("http://127.0.0.1:5555/callback?code=abc&state=s&iss=x");
    expect(posted).toEqual([{ rid: RID, decision: "approve", owner_id: "proj-a" }]);
  });

  it("deny sends no project and follows the client redirect", async () => {
    mockFetch(
      details({ client: { ...details().client, trusted: true } }),
      "https://app.example.com/cb?error=access_denied",
    );
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Deny" }));
    await waitFor(() => expect(assign).toHaveBeenCalledOnce());
    expect(posted).toEqual([{ rid: RID, decision: "deny", owner_id: null }]);
    expect(screen.queryByText("Unverified app")).not.toBeInTheDocument();
  });

  it("refuses to navigate to a script URL even if the server said so", async () => {
    mockFetch(details(), "javascript:alert(1)");
    renderPage();
    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByText(/redirect address was refused/)).toBeInTheDocument();
    expect(assign).not.toHaveBeenCalled();
  });

  it("cannot approve without a project", async () => {
    mockFetch(details({ projects: [] }), "https://x.example.com/");
    renderPage();
    expect(await screen.findByText(/don't belong to any project/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
  });
});

describe("upstream accounts logic", () => {
  test("callback result toast", () => {
    expect(upstreamResult({})).toBeNull();
    expect(upstreamResult({ upstream: "files", status: "connected" })).toEqual({
      ok: true,
      message: 'Connected your account for "files"',
    });
    const err = upstreamResult({ upstream: "files", status: "error", reason: "mismatch" });
    expect(err?.ok).toBe(false);
    expect(err?.message).toContain("another account");
    // Unknown reasons never echo attacker-chosen text.
    const odd = upstreamResult({ status: "error", reason: "<script>" });
    expect(odd?.message).not.toContain("<script>");
  });

  test("only https (or loopback http) authorization URLs are followed", () => {
    expect(safeAuthorizeUrl("https://as.example.com/authorize?x=1")).toBe(
      "https://as.example.com/authorize?x=1",
    );
    expect(safeAuthorizeUrl("http://127.0.0.1:9000/authorize")).not.toBeNull();
    expect(safeAuthorizeUrl("http://as.example.com/authorize")).toBeNull();
    expect(safeAuthorizeUrl("javascript:alert(1)")).toBeNull();
    expect(safeAuthorizeUrl(42)).toBeNull();
  });
});
