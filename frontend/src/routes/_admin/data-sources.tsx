import { createFileRoute, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { DataSourcesPage } from "@/features/data-sources/data-sources-page";
import { atLeast, uiContextQuery } from "@/features/session/api";

const search = z.object({
  tab: z
    .enum(["gpu-hosts", "nodes", "clusters", "integrations", "port-access"])
    .catch("gpu-hosts")
    .default("gpu-hosts"),
});

export const Route = createFileRoute("/_admin/data-sources")({
  validateSearch: search,
  beforeLoad: async ({ context, search: s }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (!atLeast(ctx, "manager")) throw redirect({ to: "/" });
    if (s.tab === "port-access") {
      throw redirect({
        to: "/observe/infrastructure",
        search: { tab: "port-access", range: "1h" },
        replace: true,
      });
    }
  },
  component: DataSourcesPage,
});
