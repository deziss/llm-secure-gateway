import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { AlertsPage } from "@/features/observe/alerts/alerts-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z.enum(["incidents", "rules", "inbox"]).catch("incidents").default("incidents"),
});

export const Route = createFileRoute("/_admin/observe/alerts")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "admin")) throw redirect({ to: "/" });
  },
  component: AlertsPage,
});
