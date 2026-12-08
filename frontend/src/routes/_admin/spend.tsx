import { createFileRoute, redirect } from "@tanstack/react-router";
import { atLeast, uiContextQuery } from "@/features/session/api";
import { SpendPage } from "@/features/spend/spend-page";

export const Route = createFileRoute("/_admin/spend")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: SpendPage,
});
