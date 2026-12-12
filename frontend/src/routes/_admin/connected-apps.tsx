import { createFileRoute } from "@tanstack/react-router";
import { ConnectedAppsPage } from "@/features/mcp/connected-apps-page";

/** Any signed-in user: the MCP apps they connected, and a way to cut them off. */
export const Route = createFileRoute("/_admin/connected-apps")({
  component: ConnectedAppsPage,
});
