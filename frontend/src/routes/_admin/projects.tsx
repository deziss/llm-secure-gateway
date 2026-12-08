import { createFileRoute, redirect } from "@tanstack/react-router";
import { ProjectsPage } from "@/features/projects/projects-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

export const Route = createFileRoute("/_admin/projects")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "developer")) throw redirect({ to: "/" });
  },
  component: ProjectsPage,
});
