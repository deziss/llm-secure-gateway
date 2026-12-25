import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { ConmanPage } from "@/features/conman/conman-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z.enum(["stacks", "servers", "k8s", "config"]).catch("stacks").default("stacks"),
});

export const Route = createFileRoute("/_admin/conman")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: ConmanPage,
});
