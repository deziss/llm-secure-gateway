import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ModelsPage } from "@/features/observe/models/models-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  view: z.enum(["models", "groups"]).catch("models").default("models"),
  range: z.enum(["1s", "1h", "6h", "24h", "7d", "30d"]).catch("1h").default("1h"),
});

export const Route = createFileRoute("/_admin/observe/models/")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: ModelsPage,
});
