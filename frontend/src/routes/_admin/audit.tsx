import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { AuditPage } from "@/features/audit/audit-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z.enum(["log", "secops"]).catch("log").default("log"),
  q: z.string().max(200).catch("").default(""),
  event: z.string().max(100).catch("").default(""),
  decision: z.enum(["", "allow", "deny", "error"]).catch("").default(""),
  hours: z.enum(["1h", "24h", "7d", "30d", "all"]).catch("24h").default("24h"),
  /** Include routine allowed requests. */
  routine: z.boolean().catch(false).default(false),
  page: z.coerce.number().int().min(0).catch(0).default(0),
});

export const Route = createFileRoute("/_admin/audit")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: AuditPage,
});
