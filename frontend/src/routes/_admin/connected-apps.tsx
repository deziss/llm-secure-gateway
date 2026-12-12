import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { ConnectedAppsPage } from "@/features/mcp/connected-apps-page";

/**
 * Any signed-in user: the MCP apps they connected, and a way to cut them off;
 * plus their own accounts on per-user (oauth_user) upstream servers.
 * `connect` highlights a server an MCP client said needs connecting (it never
 * starts the flow by itself); `upstream`/`status`/`reason` report the callback.
 */
export const Route = createFileRoute("/_admin/connected-apps")({
  validateSearch: z.object({
    connect: z.string().max(64).optional(),
    upstream: z.string().max(64).optional(),
    status: z.enum(["connected", "error"]).optional(),
    reason: z.string().max(32).optional(),
  }),
  component: ConnectedAppsRoute,
});

function ConnectedAppsRoute() {
  const search = Route.useSearch();
  return <ConnectedAppsPage search={search} />;
}
