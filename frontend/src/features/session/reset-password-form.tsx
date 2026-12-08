import { Link } from "@tanstack/react-router";
import { type FormEvent, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { api } from "@/lib/api";
import { passwordError, resetErrorMessage } from "./auth-logic";
import { AuthShell, authLinkClass } from "./auth-shell";
import { PasswordInput } from "./password-input";

type Stage = "checking" | "invalid" | "form" | "done";

/** Reached from the emailed link: /app/reset-password?token=... */
export function ResetPasswordForm({ token }: { token: string }) {
  const [stage, setStage] = useState<Stage>(token ? "checking" : "invalid");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [errors, setErrors] = useState<Record<string, string | undefined>>({});
  const [formError, setFormError] = useState<string>();
  const [pending, setPending] = useState(false);

  useEffect(() => {
    if (!token) return;
    let live = true;
    // Check the token before showing the form, so a dead link fails early.
    api("/auth/verify-forgot-password-token", {
      method: "POST",
      body: { token },
      allow401: true,
    })
      .then(() => live && setStage("form"))
      .catch(() => live && setStage("invalid"));
    return () => {
      live = false;
    };
  }, [token]);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const next = {
      password: passwordError(password),
      confirm: password !== confirm ? "Passwords do not match." : undefined,
    };
    setErrors(next);
    setFormError(undefined);
    if (Object.values(next).some(Boolean)) return;
    setPending(true);
    try {
      await api("/auth/reset-password", {
        method: "POST",
        body: { token, password },
        allow401: true,
      });
      setStage("done");
    } catch (err) {
      setFormError(resetErrorMessage(err));
    } finally {
      setPending(false);
    }
  }

  if (stage === "checking") {
    return (
      <AuthShell title="Checking your link" subtitle="LLM Gateway">
        <p role="status" className="text-sm text-ink-muted">
          One moment while we check the reset link.
        </p>
      </AuthShell>
    );
  }

  if (stage === "invalid") {
    return (
      <AuthShell title="Invalid or expired link" subtitle="LLM Gateway">
        <div className="grid gap-4">
          <p className="text-sm text-ink-muted">
            This reset link has expired or was already used. Request a new one.
          </p>
          <Link
            to="/forgot-password"
            className="inline-flex h-9 items-center justify-center rounded-control border border-hairline bg-raised px-4 text-sm font-medium text-ink hover:bg-inset"
          >
            Request a new link
          </Link>
        </div>
      </AuthShell>
    );
  }

  if (stage === "done") {
    return (
      <AuthShell title="Password updated" subtitle="LLM Gateway">
        <div role="status" className="grid gap-4">
          <p className="text-sm text-ink">
            Your password has been changed. Sign in with the new one.
          </p>
          <Link
            to="/login"
            className="inline-flex h-9 items-center justify-center rounded-control bg-accent px-4 text-sm font-medium text-accent-ink hover:bg-accent-hover"
          >
            Sign in
          </Link>
        </div>
      </AuthShell>
    );
  }

  return (
    <AuthShell title="Choose a new password" subtitle="At least 8 characters.">
      <form onSubmit={submit} noValidate className="grid gap-4">
        <Field label="New password" hint="At least 8 characters." error={errors.password}>
          {(p) => (
            <PasswordInput
              {...p}
              autoComplete="new-password"
              autoFocus
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          )}
        </Field>
        <Field label="Confirm new password" error={errors.confirm}>
          {(p) => (
            <PasswordInput
              {...p}
              autoComplete="new-password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
            />
          )}
        </Field>
        {formError && (
          <p role="alert" className="text-caption text-down">
            {formError}
          </p>
        )}
        <Button type="submit" variant="primary" className="w-full" loading={pending}>
          {pending ? "Saving" : "Set new password"}
        </Button>
      </form>
      <p className="mt-6 text-center text-caption text-ink-muted">
        <Link to="/login" className={authLinkClass}>
          Back to sign in
        </Link>
      </p>
    </AuthShell>
  );
}
