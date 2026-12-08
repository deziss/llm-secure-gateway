import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { TracesPage } from "@/features/observe/traces/traces-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z.enum(["live", "agents"]).catch("live").default("live"),
});

export const Route = createFileRoute("/_admin/observe/traces")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: TracesPage,
});
