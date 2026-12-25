import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { InfrastructurePage } from "@/features/observe/infrastructure/infrastructure-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z
    .enum(["fleet", "gpus", "nodes", "deployments", "gateway", "port-access"])
    .catch("fleet")
    .default("fleet"),
  range: z.enum(["1h", "6h", "24h", "7d", "30d"]).catch("1h").default("1h"),
});

export const Route = createFileRoute("/_admin/observe/infrastructure")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: InfrastructurePage,
});
