import { Link } from "@tanstack/react-router";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { emailError, passwordError, registerErrorMessage } from "./auth-logic";
import { AuthShell, authLinkClass } from "./auth-shell";
import { PasswordInput } from "./password-input";

export function RegisterForm({ registration }: { registration: boolean }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [invite, setInvite] = useState("");
  const [errors, setErrors] = useState<Record<string, string | undefined>>({});
  const [formError, setFormError] = useState<string>();
  const [pending, setPending] = useState(false);
  const [done, setDone] = useState(false);

  if (!registration) {
    return (
      <AuthShell title="Registration is closed" subtitle="LLM Gateway">
        <p className="text-sm text-ink-muted">
          New accounts are created by an admin. If you need access, ask the person who runs this
          gateway.
        </p>
        <p className="mt-6 text-caption text-ink-muted">
          Already have an account?{" "}
          <Link to="/login" className={authLinkClass}>
            Sign in
          </Link>
        </p>
      </AuthShell>
    );
  }

  if (done) {
    return (
      <AuthShell title="Account created" subtitle="LLM Gateway">
        <div role="status" className="grid gap-4">
          <p className="text-sm text-ink">
            Your account is ready. New accounts start with the Viewer role; an admin can change it.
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

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const next = {
      email: emailError(email),
      password: passwordError(password),
      confirm: password !== confirm ? "Passwords do not match." : undefined,
    };
    setErrors(next);
    setFormError(undefined);
    if (Object.values(next).some(Boolean)) return;
    setPending(true);
    try {
      await api("/auth/register", {
        method: "POST",
        body: {
          email: email.trim(),
          password,
          ...(invite.trim() ? { invite_code: invite.trim() } : {}),
        },
        allow401: true,
      });
      setDone(true);
    } catch (err) {
      setFormError(registerErrorMessage(err));
    } finally {
      setPending(false);
    }
  }

  return (
    <AuthShell
      title="Create an account"
      subtitle="Use your work email. Passwords need 8 characters or more."
    >
      <form onSubmit={submit} noValidate className="grid gap-4">
        <Field label="Email" error={errors.email}>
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
        <Field label="Password" hint="At least 8 characters." error={errors.password}>
          {(p) => (
            <PasswordInput
              {...p}
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          )}
        </Field>
        <Field label="Confirm password" error={errors.confirm}>
          {(p) => (
            <PasswordInput
              {...p}
              autoComplete="new-password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
            />
          )}
        </Field>
        <Field
          label="Invite code"
          hint="Only needed if this gateway requires an invite. Leave blank otherwise."
        >
          {(p) => (
            <Input
              {...p}
              autoComplete="off"
              spellCheck={false}
              value={invite}
              onChange={(e) => setInvite(e.target.value)}
              className="readout"
            />
          )}
        </Field>
        {formError && (
          <p role="alert" className="text-caption text-down">
            {formError}
          </p>
        )}
        <Button type="submit" variant="primary" className="w-full" loading={pending}>
          {pending ? "Creating account" : "Create account"}
        </Button>
      </form>
      <p className="mt-6 text-center text-caption text-ink-muted">
        Already have an account?{" "}
        <Link to="/login" className={authLinkClass}>
          Sign in
        </Link>
      </p>
    </AuthShell>
  );
}
