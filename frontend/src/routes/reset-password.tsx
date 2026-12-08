import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { ResetPasswordForm } from "@/features/session/reset-password-form";

const search = z.object({ token: z.string().catch("").default("") });

export const Route = createFileRoute("/reset-password")({
  validateSearch: search,
  component: ResetPasswordPage,
});

function ResetPasswordPage() {
  const { token } = Route.useSearch();
  return <ResetPasswordForm token={token} />;
}
