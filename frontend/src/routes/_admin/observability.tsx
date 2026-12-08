import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ObservabilityPage } from "@/features/observability/observability-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z
    .enum([
      "models",
      "groups",
      "gpus",
      "infrastructure",
      "deployments",
      "gateway",
      "traces",
      "integrations",
      "agents",
      "alerts",
      "port-access",
    ])
    .catch("models")
    .default("models"),
});

export const Route = createFileRoute("/_admin/observability")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: ObservabilityPage,
});
