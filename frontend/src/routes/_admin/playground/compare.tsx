import { createFileRoute } from "@tanstack/react-router";
import { ComparePage } from "@/features/playground/compare/compare-page";

export const Route = createFileRoute("/_admin/playground/compare")({
  component: ComparePage,
});
