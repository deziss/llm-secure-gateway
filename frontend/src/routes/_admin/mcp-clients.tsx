import { createFileRoute, redirect } from "@tanstack/react-router";
import { McpClientsPage } from "@/features/mcp/clients-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

export const Route = createFileRoute("/_admin/mcp-clients")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: McpClientsPage,
});
