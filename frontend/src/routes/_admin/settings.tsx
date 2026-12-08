import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { atLeast, uiContextQuery } from "@/features/session/api";
import { SETTINGS_TABS } from "@/features/settings/logic";
import { SettingsPage } from "@/features/settings/settings-page";

const search = z.object({
  tab: z.enum(SETTINGS_TABS).catch("general").default("general"),
});

export const Route = createFileRoute("/_admin/settings")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
  },
  component: SettingsPage,
});
