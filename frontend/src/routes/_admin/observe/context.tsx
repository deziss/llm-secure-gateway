import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ContextPage } from "@/features/observe/context/context-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z.enum(["sessions", "settings"]).catch("sessions").default("sessions"),
});

export const Route = createFileRoute("/_admin/observe/context")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: ContextPage,
});
