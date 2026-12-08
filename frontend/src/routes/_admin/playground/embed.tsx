import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { EmbedPage } from "@/features/playground/embed/embed-page";

const search = z.object({
  view: z.enum(["map", "matrix", "search"]).catch("map").default("map"),
});

export const Route = createFileRoute("/_admin/playground/embed")({
  validateSearch: search,
  component: EmbedPage,
});
