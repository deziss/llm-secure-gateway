import { createFileRoute, redirect, useNavigate } from "@tanstack/react-router";
import { z } from "zod";
import { uiContextQuery } from "@/features/session/api";
import { LoginForm } from "@/features/session/login-form";

const search = z.object({ next: z.string().optional() });

/** Only same-app paths may be a post-login target (no open redirect). */
export const safeNext = (next?: string) =>
  next?.startsWith("/") && !next.startsWith("//") ? next : "/";

export const Route = createFileRoute("/login")({
  validateSearch: search,
  beforeLoad: async ({ context, search }) => {
    const ctx = await context.queryClient.ensureQueryData(uiContextQuery);
    if (ctx.user) throw redirect({ to: safeNext(search.next) });
  },
  component: LoginPage,
});

function LoginPage() {
  const { next } = Route.useSearch();
  const navigate = useNavigate();
  return <LoginForm onSuccess={() => navigate({ to: safeNext(next) })} />;
}
