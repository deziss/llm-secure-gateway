import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { integrationsQuery } from "./api";
import type { Integration, IntegrationField, ProbeResult } from "./types";

/** Body for PUT/test: config holds plain values, secrets holds replacements, blank secrets keep the stored value. */
type Values = Record<string, string>;

export function useIntegrationActions() {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const refresh = () => qc.invalidateQueries({ queryKey: integrationsQuery.queryKey });
  const toggle = useApiMutation(
    ({ name, enabled }: { name: string; enabled: boolean }) =>
      api(`/admin/observability/integrations/${encodeURIComponent(name)}/enabled`, {
        method: "POST",
        body: { enabled },
      }),
    {
      success: (_r, v) => (v.enabled ? "Integration turned on" : "Integration turned off"),
      onSuccess: () => void refresh(),
    },
  );
  const remove = useApiMutation(
    (name: string) =>
      api(`/admin/observability/integrations/${encodeURIComponent(name)}`, { method: "DELETE" }),
    { success: "Integration removed", onSuccess: () => void refresh() },
  );
  const removeWithConfirm = async (i: Integration) => {
    const ok = await confirm({
      title: `Remove ${i.title}?`,
      body: "Stored settings and keys for this integration are deleted. Environment variables are not changed.",
      confirmLabel: "Remove",
      danger: true,
    });
    if (ok) remove.mutate(i.name);
  };
  return { toggle, removeWithConfirm };
}

export function probeText(r: ProbeResult) {
  if (r.ok) return { ok: true, text: r.message ?? "Connected" };
  return { ok: false, text: r.message ?? r.error ?? "The test failed" };
}

export function IntegrationDialog({
  integration: i,
  onClose,
}: {
  integration: Integration;
  onClose: () => void;
}) {
  const fields = i.fields ?? [];
  const [values, setValues] = useState<Values>(() =>
    Object.fromEntries(
      fields
        .filter((f) => !f.secret)
        .map((f) => [
          f.key,
          f.type === "bool" ? (f.value === "true" ? "true" : "false") : (f.value ?? ""),
        ]),
    ),
  );
  const [secrets, setSecrets] = useState<Values>({});
  const [clear, setClear] = useState<string[]>([]);
  const [enabled, setEnabled] = useState(i.enabled);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();

  const body = () => ({
    enabled,
    config: Object.fromEntries(
      fields.filter((f) => !f.secret).map((f) => [f.key, values[f.key] ?? ""]),
    ),
    secrets: Object.fromEntries(Object.entries(secrets).filter(([, v]) => v.trim() !== "")),
    clear_secrets: clear,
  });
  const save = useApiMutation(
    () =>
      api(`/admin/observability/integrations/${encodeURIComponent(i.name)}`, {
        method: "PUT",
        body: body(),
      }),
    {
      success: `${i.title} saved`,
      invalidate: [integrationsQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  const test = useApiMutation(
    () =>
      api<ProbeResult>(`/admin/observability/integrations/${encodeURIComponent(i.name)}/test`, {
        method: "POST",
        body: body(),
      }),
    { onSuccess: (r) => setResult(probeText(r)) },
  );

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Configure ${i.title}`}
      description={i.description}
      size="lg"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate(undefined);
        }}
        className="grid gap-4"
      >
        {fields.length === 0 && (
          <p className="text-sm text-ink-muted">This integration has no settings to fill in.</p>
        )}
        {fields.map((f) => (
          <FieldInput
            key={f.key}
            f={f}
            values={values}
            setValues={setValues}
            secrets={secrets}
            setSecrets={setSecrets}
            clear={clear}
            setClear={setClear}
          />
        ))}
        <Switch
          checked={enabled}
          onCheckedChange={setEnabled}
          label="Turn on"
          description="Exports run only while this is on."
        />
        {result && (
          <p className={result.ok ? "text-sm text-ok" : "text-sm text-down"} role="status">
            {result.ok ? "Test accepted: " : "Test failed: "}
            {result.text}
          </p>
        )}
        <div className="flex flex-wrap justify-end gap-2">
          <Button
            variant="secondary"
            loading={test.isPending}
            onClick={() => test.mutate(undefined)}
          >
            Send test span
          </Button>
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            Save
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

function FieldInput({
  f,
  values,
  setValues,
  secrets,
  setSecrets,
  clear,
  setClear,
}: {
  f: IntegrationField;
  values: Values;
  setValues: (v: Values) => void;
  secrets: Values;
  setSecrets: (v: Values) => void;
  clear: string[];
  setClear: (v: string[]) => void;
}) {
  if (f.secret) {
    const cleared = clear.includes(f.key);
    return (
      <Field
        label={f.label}
        hint={
          cleared
            ? "Will be removed on save."
            : f.set
              ? "Stored. Type a value to replace it, or leave blank to keep it."
              : f.help || undefined
        }
      >
        {(p) => (
          <div className="grid gap-2">
            <Input
              {...p}
              type="password"
              autoComplete="off"
              value={secrets[f.key] ?? ""}
              placeholder={f.set ? "•••• stored" : f.placeholder}
              onChange={(e) => setSecrets({ ...secrets, [f.key]: e.target.value })}
            />
            {f.set && (
              <Checkbox
                label="Remove stored value"
                checked={cleared}
                onChange={(e) =>
                  setClear(e.target.checked ? [...clear, f.key] : clear.filter((k) => k !== f.key))
                }
              />
            )}
          </div>
        )}
      </Field>
    );
  }
  if (f.type === "bool") {
    return (
      <Checkbox
        label={f.label}
        checked={values[f.key] === "true"}
        onChange={(e) => setValues({ ...values, [f.key]: e.target.checked ? "true" : "false" })}
      />
    );
  }
  return (
    <Field label={f.required ? `${f.label} (required)` : f.label} hint={f.help || undefined}>
      {(p) => (
        <Input
          {...p}
          value={values[f.key] ?? ""}
          placeholder={f.placeholder}
          onChange={(e) => setValues({ ...values, [f.key]: e.target.value })}
        />
      )}
    </Field>
  );
}
