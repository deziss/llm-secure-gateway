import { Link } from "@tanstack/react-router";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { emailError } from "./auth-logic";
import { AuthShell, authLinkClass } from "./auth-shell";

export function ForgotPasswordForm() {
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string>();
  const [pending, setPending] = useState(false);
  const [sent, setSent] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const err = emailError(email);
    setError(err);
    if (err) return;
    setPending(true);
    try {
      // The API answers the same way whether or not the account exists.
      await api("/auth/forgot-password", {
        method: "POST",
        body: { email: email.trim() },
        allow401: true,
      });
      setSent(true);
    } catch {
      setError("Can't reach the gateway. Check the connection and try again.");
    } finally {
      setPending(false);
    }
  }

  return (
    <AuthShell title="Reset your password" subtitle="LLM Gateway">
      {sent ? (
        <div role="status" className="grid gap-4">
          <p className="text-sm text-ink">
            If an account exists for <span className="readout">{email.trim()}</span>, a reset link
            is on its way. The link expires after a short time.
          </p>
          <p className="text-caption text-ink-muted">
            Check your spam folder if it does not arrive.
          </p>
        </div>
      ) : (
        <form onSubmit={submit} noValidate className="grid gap-4">
          <p className="text-sm text-ink-muted">
            Enter the email on your account and we will send a reset link.
          </p>
          <Field label="Email" error={error}>
            {(p) => (
              <Input
                {...p}
                type="email"
                autoComplete="username"
                autoFocus
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            )}
          </Field>
          <Button type="submit" variant="primary" className="w-full" loading={pending}>
            {pending ? "Sending" : "Send reset link"}
          </Button>
        </form>
      )}
      <p className="mt-6 text-center text-caption text-ink-muted">
        <Link to="/login" className={authLinkClass}>
          Back to sign in
        </Link>
      </p>
    </AuthShell>
  );
}
