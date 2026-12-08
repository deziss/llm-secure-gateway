/** Double-submit CSRF: the gateway sets a readable `csrf_token` cookie on any GET;
 * every cookie-authenticated non-GET to /admin or /auth must echo it in `X-CSRF-Token`. */
export function csrfToken(): string {
  const hit = document.cookie.split("; ").find((c) => c.startsWith("csrf_token="));
  return hit ? decodeURIComponent(hit.slice("csrf_token=".length)) : "";
}

const SAFE = new Set(["GET", "HEAD", "OPTIONS"]);

export function withCsrf(init: RequestInit = {}): RequestInit {
  const method = (init.method ?? "GET").toUpperCase();
  if (SAFE.has(method)) return { credentials: "include", ...init };
  const headers = new Headers(init.headers);
  headers.set("X-CSRF-Token", csrfToken());
  return { credentials: "include", ...init, headers };
}
