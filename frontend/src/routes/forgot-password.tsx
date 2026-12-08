import { createFileRoute, redirect } from "@tanstack/react-router";
import { uiContextQuery } from "@/features/session/api";
import { ForgotPasswordForm } from "@/features/session/forgot-password-form";

export const Route = createFileRoute("/forgot-password")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (ctx.user) throw redirect({ to: "/" });
  },
  component: ForgotPasswordForm,
});
