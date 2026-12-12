import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Boxes, KeyRound, ShieldAlert } from "lucide-react";
import { type FormEvent, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { FieldError, Input, Label } from "@/components/ui/input";
import { ApiError } from "@/lib/errors";
import { login, ssoLoginUrl, uiContextQuery, useUIContext } from "./api";

const REMEMBER_KEY = "login.remember";

export function loginErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 400) return "Email or password is wrong.";
    if (
      err.status === 403 &&
      (err.detail as { detail?: unknown } | null)?.detail === "SSO_REQUIRED"
    )
      return "This gateway uses single sign-on. Sign in with your identity provider instead.";
    if (err.status === 403)
      return "Your security token expired. Reload the page and sign in again.";
    if (err.status === 429)
      return "Too many failed attempts. The account is locked for a few minutes.";
    return `Sign-in failed (HTTP ${err.status}).`;
  }
  return "Can't reach the gateway. Check that it is running and try again.";
}

/** Messages for the `sso_error` codes the gateway's SSO callback redirects with. */
const SSO_ERRORS: Record<string, string> = {
  state: "The sign-in took too long or was started in another tab. Try again.",
  token: "The identity provider's response could not be verified. Try again or ask an admin.",
  idp_error: "The identity provider refused the sign-in.",
  unavailable: "The identity provider can't be reached right now. Try again later.",
  domain_denied: "Your email domain is not allowed to sign in here.",
  tenant_denied: "Your organization is not allowed to sign in here.",
  group_required: "Your account is not in a group that has access to this gateway.",
  email_missing: "The identity provider did not share your email address.",
  email_unverified: "Your email address is not verified at the identity provider.",
  not_linked:
    "An account with your email already exists. Ask an admin to allow linking, or sign in with your password.",
  superuser_link_blocked:
    "This email belongs to an admin, manager or superuser account, which can't be linked to single sign-on. Use the password sign-in.",
  no_account: "There is no gateway account for you. Ask an admin to create one.",
  inactive: "Your account is disabled. Ask an admin to turn it back on.",
};

export function ssoErrorMessage(code: string | undefined): string | undefined {
  if (!code) return undefined;
  return SSO_ERRORS[code] ?? "Single sign-on failed. Try again or ask an admin.";
}

export function LoginForm({
  onSuccess,
  next = "/",
  ssoError,
}: {
  onSuccess: () => void;
  next?: string;
  ssoError?: string;
}) {
  const ctx = useUIContext();
  const providers = ctx.sso_providers ?? [];
  const passwordLogin = ctx.password_login !== false;
  const [showPassword, setShowPassword] = useState(passwordLogin);
  const ssoErrorText = ssoErrorMessage(ssoError);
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

        {ssoErrorText && (
          <p
            role="alert"
            className="mb-4 flex gap-2 rounded-control bg-down-soft p-3 text-caption text-down"
          >
            <ShieldAlert className="size-4 shrink-0" aria-hidden />
            {ssoErrorText}
          </p>
        )}

        {providers.length > 0 && (
          <div className="mb-6 grid gap-2">
            {providers.map((p) => (
              <a
                key={p.id}
                href={ssoLoginUrl(p.id, next, remember)}
                className="inline-flex min-h-10 items-center justify-center gap-2 rounded-control border border-hairline bg-raised px-4 text-sm font-medium text-ink hover:bg-inset"
              >
                <KeyRound className="size-4" aria-hidden />
                Sign in with {p.label}
              </a>
            ))}
            {showPassword && (
              <p className="mt-2 text-center text-caption text-ink-faint">or use your password</p>
            )}
          </div>
        )}

        {!showPassword && (
          <button
            type="button"
            onClick={() => setShowPassword(true)}
            className="w-full text-center text-caption text-ink-muted hover:text-ink hover:underline"
          >
            Administrator sign-in
          </button>
        )}

        {showPassword && (
          <form
            onSubmit={submit}
            className="space-y-4"
            aria-describedby={error ? errId : undefined}
          >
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
        )}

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
