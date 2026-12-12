import type { ConsentClient, ConsentDetails, McpClient } from "./oauth-api";

/** Pure helpers for the MCP OAuth consent page and the client/connection screens. */

const RID_RE = /^[A-Za-z0-9_-]{16,128}$/;

/** The authorization request id is opaque base64url; anything else is not ours. */
export const validRid = (rid: unknown): rid is string =>
  typeof rid === "string" && RID_RE.test(rid);

/** Where an anonymous visitor goes first: the login page, then straight back here. */
export const loginRedirectFor = (rid: string) => ({
  to: "/login" as const,
  search: { next: `/oauth/consent?rid=${encodeURIComponent(rid)}` },
});

const BLOCKED_SCHEMES = new Set(["javascript:", "data:", "vbscript:", "file:", "blob:", "about:"]);

/**
 * The gateway builds the redirect from the client's registered redirect_uri, so
 * it is already vetted; this is a second line against a script URL ever being
 * navigated to. Private-use schemes (cursor://, vscode://) and loopback http stay allowed.
 */
export function safeClientRedirect(target: unknown): string | null {
  if (typeof target !== "string" || target.length === 0 || target.length > 4096) return null;
  let url: URL;
  try {
    url = new URL(target);
  } catch {
    return null;
  }
  if (BLOCKED_SCHEMES.has(url.protocol)) return null;
  if (url.protocol === "http:") {
    const host = url.hostname.replace(/^\[|\]$/g, "");
    if (host !== "127.0.0.1" && host !== "localhost" && host !== "::1") return null;
  }
  return url.toString();
}

export interface TrustView {
  tone: "ok" | "warn";
  label: string;
  /** Shown prominently above the buttons when set. */
  warning: string | null;
}

export function clientTrust(client: Pick<ConsentClient, "trusted" | "kind" | "domain">): TrustView {
  if (client.trusted) return { tone: "ok", label: "Verified by your administrator", warning: null };
  const where = client.domain ? ` It identifies itself from ${client.domain}.` : "";
  return {
    tone: "warn",
    label: "Unverified app",
    warning:
      client.kind === "cimd"
        ? `Your administrator has not verified this app.${where} Only continue if you started this connection yourself and recognise the app.`
        : "Your administrator has not verified this app. Only continue if you started this connection yourself.",
  };
}

const SCOPE_TEXT: Record<string, string> = {
  "mcp:tools": "List and call the MCP tools the chosen project may use, as you",
};

export const scopeDescription = (scope: string) => SCOPE_TEXT[scope] ?? scope;

/** Preselect the only project; with several the user must choose. */
export const defaultProject = (projects: ConsentDetails["projects"]) =>
  projects.length === 1 ? (projects[0]?.id ?? "") : "";

export function canApprove(details: Pick<ConsentDetails, "projects">, ownerId: string): boolean {
  return ownerId !== "" && details.projects.some((p) => p.id === ownerId);
}

/** "/mcp" reads as "all MCP servers"; "/mcp/files" as "the files server". */
export function resourceLabel(path: string | null | undefined): string {
  if (!path || path === "/mcp") return "All MCP servers you may use";
  return `MCP server "${path.replace(/^\/mcp\//, "")}"`;
}

export function clientKindLabel(kind: McpClient["kind"]): string {
  if (kind === "cimd") return "Metadata URL";
  if (kind === "preregistered") return "Pre-registered";
  if (kind === "dcr") return "Dynamic";
  return kind;
}

/** Newline/comma separated redirect URIs for the create form. */
export function parseRedirectUris(text: string): { uris: string[]; error: string | null } {
  const uris = text
    .split(/[\n,]/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (uris.length === 0) return { uris, error: "Add at least one redirect URI" };
  if (uris.length > 20) return { uris, error: "At most 20 redirect URIs" };
  for (const u of uris) {
    let parsed: URL;
    try {
      parsed = new URL(u);
    } catch {
      return { uris, error: `Not a URL: ${u}` };
    }
    if (BLOCKED_SCHEMES.has(parsed.protocol)) return { uris, error: `Scheme not allowed: ${u}` };
    if (parsed.protocol === "http:" && safeClientRedirect(u) === null) {
      return { uris, error: `Plain http only on 127.0.0.1 or localhost: ${u}` };
    }
    if (parsed.hash) return { uris, error: `No #fragment: ${u}` };
  }
  return { uris, error: null };
}

const UPSTREAM_REASONS: Record<string, string> = {
  expired: "The connection attempt expired or was already used. Try again.",
  mismatch: "This connection was started by another account. Start it again yourself.",
  denied: "The connection was cancelled at the upstream service.",
  issuer: "The upstream answered from an unexpected authorization server, so nothing was saved.",
  invalid: "The upstream sent an invalid response.",
  failed: "The upstream service refused the connection.",
};

/** Toast text for the redirect back from an upstream authorization (?upstream=&status=&reason=). */
export function upstreamResult(search: {
  upstream?: string;
  status?: string;
  reason?: string;
}): { ok: boolean; message: string } | null {
  if (!search.status) return null;
  const name = search.upstream ? `"${search.upstream}"` : "the MCP server";
  if (search.status === "connected")
    return { ok: true, message: `Connected your account for ${name}` };
  return {
    ok: false,
    message: `Could not connect ${name}. ${UPSTREAM_REASONS[search.reason ?? ""] ?? UPSTREAM_REASONS.failed}`,
  };
}

/** Only follow authorization URLs on https (or loopback http in development). */
export function safeAuthorizeUrl(target: unknown): string | null {
  if (typeof target !== "string" || target.length > 8192) return null;
  let url: URL;
  try {
    url = new URL(target);
  } catch {
    return null;
  }
  if (url.protocol === "https:") return url.toString();
  if (url.protocol === "http:" && safeClientRedirect(target) !== null) return url.toString();
  return null;
}
