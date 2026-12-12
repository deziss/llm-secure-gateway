import { createFileRoute, redirect } from "@tanstack/react-router";
import { McpServersPage } from "@/features/mcp/servers-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

export const Route = createFileRoute("/_admin/mcp-servers")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: McpServersPage,
});
