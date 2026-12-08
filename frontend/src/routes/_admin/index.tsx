import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { DashboardPage } from "@/features/dashboard/dashboard-page";

const search = z.object({
  range: z.enum(["1h", "24h", "7d", "30d"]).catch("24h").default("24h"),
  live: z.coerce.number().int().min(0).catch(30_000).default(30_000),
});

export const Route = createFileRoute("/_admin/")({
  validateSearch: search,
  component: DashboardPage,
});
