import { createFileRoute, redirect } from "@tanstack/react-router";
import { AliasesPage } from "@/features/aliases/aliases-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

export const Route = createFileRoute("/_admin/aliases")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: AliasesPage,
});
