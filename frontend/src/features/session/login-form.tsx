import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Boxes, ShieldAlert } from "lucide-react";
import { type FormEvent, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { FieldError, Input, Label } from "@/components/ui/input";
import { ApiError } from "@/lib/errors";
import { login, uiContextQuery, useUIContext } from "./api";

const REMEMBER_KEY = "login.remember";

export function loginErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 400) return "Email or password is wrong.";
    if (err.status === 403)
      return "Your security token expired. Reload the page and sign in again.";
    if (err.status === 429)
      return "Too many failed attempts. The account is locked for a few minutes.";
    return `Sign-in failed (HTTP ${err.status}).`;
  }
  return "Can't reach the gateway. Check that it is running and try again.";
}

export function LoginForm({ onSuccess }: { onSuccess: () => void }) {
  const ctx = useUIContext();
  const qc = useQueryClient();
  const errId = useId();
  const [error, setError] = useState<string>();
  const [pending, setPending] = useState(false);
  const [remember, setRemember] = useState(() => localStorage.getItem(REMEMBER_KEY) === "1");

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const data = new FormData(e.currentTarget);
    setPending(true);
    setError(undefined);
    localStorage.setItem(REMEMBER_KEY, remember ? "1" : "0");
    try {
      await login(String(data.get("email")), String(data.get("password")), remember);
      await qc.invalidateQueries({ queryKey: uiContextQuery.queryKey });
      await qc.fetchQuery(uiContextQuery);
      onSuccess();
    } catch (err) {
      setError(loginErrorMessage(err));
      setPending(false);
    }
  }

  return (
    <main className="grid min-h-dvh place-items-center bg-base px-4 py-12">
      <div className="w-full max-w-sm">
        <div className="mb-8 flex items-center gap-3">
          <span className="grid size-10 place-items-center rounded-panel bg-accent text-accent-ink">
            <Boxes className="size-5" aria-hidden />
          </span>
          <div>
            <h1 className="text-xl font-semibold text-ink">Sign in to LLM Gateway</h1>
            <p className="text-caption text-ink-muted">Operations console · v{ctx.version}</p>
          </div>
        </div>

        {!ctx.allow_insecure_http && window.location.protocol === "http:" && (
          <p className="mb-4 flex gap-2 rounded-control bg-warn-soft p-3 text-caption text-warn">
            <ShieldAlert className="size-4 shrink-0" aria-hidden />
            This page is served over plain HTTP. Your session cookie needs HTTPS and will not stick.
          </p>
        )}

        <form onSubmit={submit} className="space-y-4" aria-describedby={error ? errId : undefined}>
          <div className="space-y-1.5">
            <Label htmlFor="email">Email</Label>
            <Input
              id="email"
              name="email"
              type="email"
              autoComplete="username"
              required
              autoFocus
            />
          </div>
          <div className="space-y-1.5">
            <div className="flex items-baseline justify-between">
              <Label htmlFor="password">Password</Label>
              <Link to="/forgot-password" className="text-caption text-accent-fg hover:underline">
                Forgot password?
              </Link>
            </div>
            <Input
              id="password"
              name="password"
              type="password"
              autoComplete="current-password"
              required
              aria-invalid={error ? true : undefined}
            />
          </div>
          <label className="flex min-h-10 items-center gap-2 text-sm text-ink-muted">
            <input
              type="checkbox"
              checked={remember}
              onChange={(e) => setRemember(e.target.checked)}
              className="size-4 accent-[var(--color-accent)]"
            />
            Keep me signed in for {ctx.remember_days} days
          </label>
          <FieldError id={errId}>{error}</FieldError>
          <Button type="submit" variant="primary" className="w-full" loading={pending}>
            {pending ? "Signing in" : "Sign in"}
          </Button>
        </form>

        {ctx.registration && (
          <p className="mt-6 text-center text-caption text-ink-muted">
            No account?{" "}
            <Link to="/register" className="font-medium text-accent-fg hover:underline">
              Register
            </Link>
          </p>
        )}
      </div>
    </main>
  );
}
