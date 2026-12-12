import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ConsentPage } from "@/features/mcp/consent-page";
import { loginRedirectFor, validRid } from "@/features/mcp/oauth-logic";
import { uiContextQuery } from "@/features/session/api";
import { AuthShell } from "@/features/session/auth-shell";

/**
 * MCP OAuth consent, outside the admin layout. Needs the normal gateway session
 * (password or SSO); anonymous visitors sign in first and come straight back.
 */
export const Route = createFileRoute("/oauth/consent")({
  validateSearch: z.object({ rid: z.string().max(256).optional() }),
  beforeLoad: async ({ context, search }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!ctx.user && validRid(search.rid)) throw redirect(loginRedirectFor(search.rid));
  },
  component: ConsentRoute,
});

function ConsentRoute() {
  const { rid } = Route.useSearch();
  if (!validRid(rid)) {
    return (
      <AuthShell title="Connect an app">
        <p role="alert" className="text-sm text-ink">
          This link is incomplete. Start the connection again from the app.
        </p>
      </AuthShell>
    );
  }
  return <ConsentPage rid={rid} />;
}
