import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ModelDetailPage } from "@/features/observe/models/model-detail-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  timeframe: z.enum(["1s", "1h", "6h", "24h", "7d", "30d"]).catch("1h").default("1h"),
});

export const Route = createFileRoute("/_admin/observe/models/$server/$model")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: ModelDetailPage,
});
