import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { useApiMutation } from "@/lib/mutation";
import {
  createUser,
  type GatewayUser,
  type RoleValue,
  resetUserPassword,
  updateUser,
  usersQuery,
} from "./api";
import {
  type Actor,
  assignableRoles,
  isSelf,
  MIN_PASSWORD,
  ROLE_OPTIONS,
  userPatch,
  validateEmail,
  validatePassword,
} from "./users-logic";

const invalidate = [usersQuery.queryKey];

/** Add (target undefined) or edit a user. Email cannot change. */
export function UserFormDialog({
  actor,
  target,
  open,
  onClose,
}: {
  actor: Actor;
  target: GatewayUser | undefined;
  open: boolean;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => !o && onClose()}
      title={target ? "Edit user" : "Add user"}
      description={
        target
          ? target.email
          : "The account is created at once. Share the password with the user yourself."
      }
      size="sm"
    >
      {open && (
        <UserForm key={target?.id ?? "new"} actor={actor} target={target} onDone={onClose} />
      )}
    </Dialog>
  );
}

function UserForm({
  actor,
  target,
  onDone,
}: {
  actor: Actor;
  target: GatewayUser | undefined;
  onDone: () => void;
}) {
  const self = target ? isSelf(actor, target) : false;
  const roles = assignableRoles(actor);
  const [email, setEmail] = useState(target?.email ?? "");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<RoleValue>(
    target?.role ?? (roles.includes("DEVELOPER") ? "DEVELOPER" : (roles[0] ?? "VIEWER")),
  );
  const [active, setActive] = useState(target?.is_active ?? true);
  const [errors, setErrors] = useState<Record<string, string | undefined>>({});

  const save = useApiMutation(
    async () => {
      if (!target) {
        return createUser({ email: email.trim(), password, role, is_active: active });
      }
      const patch = userPatch(
        { role: target.role, is_active: target.is_active },
        { role, is_active: active },
      );
      if (Object.keys(patch).length === 0) return null;
      return updateUser(target.id, patch);
    },
    {
      success: target ? "User updated." : "User added.",
      invalidate,
      onSuccess: onDone,
    },
  );

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const next: Record<string, string | undefined> = {};
    if (!target) {
      next.email = validateEmail(email);
      next.password = validatePassword(password);
    }
    setErrors(next);
    if (Object.values(next).some(Boolean)) return;
    save.mutate(undefined);
  }

  return (
    <form onSubmit={submit} noValidate className="grid gap-4">
      <Field label="Email" error={errors.email}>
        {(p) => (
          <Input
            {...p}
            type="email"
            autoComplete="off"
            value={email}
            disabled={Boolean(target)}
            onChange={(e) => setEmail(e.target.value)}
          />
        )}
      </Field>
      {!target && (
        <Field
          label="Password"
          hint={`At least ${MIN_PASSWORD} characters.`}
          error={errors.password}
        >
          {(p) => (
            <Input
              {...p}
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          )}
        </Field>
      )}
      <Field label="Role" hint={self ? "You cannot change your own role." : undefined}>
        {(p) => (
          <Select
            {...p}
            value={role}
            disabled={self}
            onChange={(e) => setRole(e.target.value as RoleValue)}
          >
            {ROLE_OPTIONS.filter((r) => roles.includes(r.value) || r.value === role).map((r) => (
              <option key={r.value} value={r.value}>
                {r.label}
              </option>
            ))}
          </Select>
        )}
      </Field>
      <Switch
        checked={active}
        onCheckedChange={setActive}
        disabled={self}
        label="Active"
        description={
          self ? "You cannot suspend your own account." : "Suspended users cannot sign in."
        }
      />
      <div className="flex justify-end gap-2 border-t border-hairline pt-4">
        <Button onClick={onDone}>Cancel</Button>
        <Button type="submit" variant="primary" loading={save.isPending}>
          {target ? "Save changes" : "Add user"}
        </Button>
      </div>
    </form>
  );
}

/** Admin only. The user is not notified; say so in the copy. */
export function ResetPasswordDialog({
  target,
  onClose,
}: {
  target: GatewayUser | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={target !== null}
      onOpenChange={(o) => !o && onClose()}
      title="Reset password"
      description={target ? `Set a new password for ${target.email}.` : undefined}
      size="sm"
    >
      {target && <ResetForm key={target.id} target={target} onDone={onClose} />}
    </Dialog>
  );
}

function ResetForm({ target, onDone }: { target: GatewayUser; onDone: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string>();
  const reset = useApiMutation(() => resetUserPassword(target.id, password), {
    success: `Password reset for ${target.email}.`,
    onSuccess: onDone,
  });

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const err = validatePassword(password);
    setError(err);
    if (err) return;
    reset.mutate(undefined);
  }

  return (
    <form onSubmit={submit} noValidate className="grid gap-4">
      <p className="text-caption text-ink-muted">
        The user will not be notified. Tell them the new password yourself.
      </p>
      <Field label="New password" hint="At least 8 characters." error={error}>
        {(p) => (
          <Input
            {...p}
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        )}
      </Field>
      <div className="flex justify-end gap-2 border-t border-hairline pt-4">
        <Button onClick={onDone}>Cancel</Button>
        <Button type="submit" variant="primary" loading={reset.isPending}>
          Reset password
        </Button>
      </div>
    </form>
  );
}
