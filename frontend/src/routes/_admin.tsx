import { createFileRoute, Outlet, redirect } from "@tanstack/react-router";
import { AppShell } from "@/app/shell/app-shell";
import { uiContextQuery } from "@/features/session/api";

/** Layout for every signed-in screen. */
export const Route = createFileRoute("/_admin")({
  beforeLoad: async ({ context, location }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!ctx.user) throw redirect({ to: "/login", search: { next: location.href } });
  },
  component: () => (
    <AppShell>
      <Outlet />
    </AppShell>
  ),
});
