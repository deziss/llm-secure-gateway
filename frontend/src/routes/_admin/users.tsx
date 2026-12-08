import { createFileRoute, redirect } from "@tanstack/react-router";
import { atLeast, uiContextQuery } from "@/features/session/api";
import { UsersPage } from "@/features/users/users-page";

export const Route = createFileRoute("/_admin/users")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: UsersPage,
});
