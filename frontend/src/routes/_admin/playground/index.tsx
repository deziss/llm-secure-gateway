import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { ApiTesterPage } from "@/features/playground/api-tester/api-tester-page";

const search = z.object({
  tab: z.enum(["body", "headers", "stream", "code"]).catch("body").default("body"),
});

export const Route = createFileRoute("/_admin/playground/")({
  validateSearch: search,
  component: ApiTesterPage,
});
