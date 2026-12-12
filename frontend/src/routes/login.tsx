import { createFileRoute, redirect, useNavigate } from "@tanstack/react-router";
import { z } from "zod";
import { uiContextQuery } from "@/features/session/api";
import { LoginForm } from "@/features/session/login-form";

const search = z.object({
  next: z.string().optional(),
  sso_error: z.string().max(64).optional(),
});

/**
 * Only same-app paths may be a post-login target (no open redirect). Mirrors the
 * gateway's auth/sso/state.safe_next: the target also rides through the SSO round trip.
 */
export const safeNext = (next?: string) => {
  if (!next || next.length > 2048 || !next.startsWith("/") || next.startsWith("//")) return "/";
  // biome-ignore lint/suspicious/noControlCharactersInRegex: rejecting control characters is the point
  if (/[\\\u0000-\u001f\u007f]/.test(next)) return "/";
  return next;
};

export const Route = createFileRoute("/login")({
  validateSearch: search,
  beforeLoad: async ({ context, search }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    // href, not to: the target may carry a query (/oauth/consent?rid=...).
    if (ctx.user) throw redirect({ href: safeNext(search.next) });
  },
  component: LoginPage,
});

function LoginPage() {
  const { next, sso_error } = Route.useSearch();
  const navigate = useNavigate();
  return (
    <LoginForm
      next={safeNext(next)}
      ssoError={sso_error}
      onSuccess={() => navigate({ href: safeNext(next) })}
    />
  );
}
