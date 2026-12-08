import { createFileRoute, redirect } from "@tanstack/react-router";
import { uiContextQuery, useUIContext } from "@/features/session/api";
import { RegisterForm } from "@/features/session/register-form";

export const Route = createFileRoute("/register")({
  beforeLoad: async ({ context }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (ctx.user) throw redirect({ to: "/" });
  },
  component: RegisterPage,
});

function RegisterPage() {
  const ctx = useUIContext();
  return <RegisterForm registration={ctx.registration} />;
}
