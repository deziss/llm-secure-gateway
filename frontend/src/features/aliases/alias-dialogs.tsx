import { Plus, X } from "lucide-react";
import { type FormEvent, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, FieldAction, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import type { ModelServer } from "@/features/servers/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { aliasKeys, type FallbackChain } from "./api";
import {
  type AliasValues,
  type ChainValues,
  type FormErrors,
  newTarget,
  toAliasPayload,
  toChainPayload,
  validateAlias,
  validateChain,
} from "./logic";

const serverLabel = (s: ModelServer) => `${s.name} (${s.server_type})`;

export function AliasDialog({
  open,
  onOpenChange,
  servers,
  chains,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  servers: ModelServer[];
  chains: FallbackChain[];
}) {
  const [v, setV] = useState<AliasValues>({
    alias: "",
    backendName: "",
    modelName: "",
    chainId: "",
  });
  const [errors, setErrors] = useState<FormErrors>({});
  const listId = useId();
  const models = servers.find((s) => s.name === v.backendName)?.models ?? [];
  const set = <K extends keyof AliasValues>(k: K, val: AliasValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));

  const save = useApiMutation(
    () => api("/admin/aliases", { method: "POST", body: toAliasPayload(v) }),
    {
      success: `Alias '${v.alias.trim()}' added`,
      invalidate: [aliasKeys.aliases],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateAlias(v);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Add alias"
      description="A virtual model name clients can send. It resolves to one real model on one server."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="alias-form" loading={save.isPending}>
            Add alias
          </Button>
        </>
      }
    >
      <form id="alias-form" onSubmit={submit} noValidate className="grid gap-4">
        <Field
          label="Virtual model name"
          error={errors.alias}
          hint="What clients send as the model field."
        >
          {(p) => (
            <Input
              {...p}
              className="readout"
              value={v.alias}
              onChange={(e) => set("alias", e.target.value)}
              autoComplete="off"
            />
          )}
        </Field>
        <Field label="Target server" error={errors.backendName}>
          {(p) => (
            <Select
              {...p}
              value={v.backendName}
              onChange={(e) => set("backendName", e.target.value)}
            >
              <option value="">Choose a server</option>
              {servers.map((s) => (
                <option key={s.name} value={s.name}>
                  {serverLabel(s)}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field
          label="Real model name"
          error={errors.modelName}
          hint={models.length ? "Suggestions come from the server's model list." : undefined}
        >
          {(p) => (
            <>
              <Input
                {...p}
                className="readout"
                list={listId}
                value={v.modelName}
                onChange={(e) => set("modelName", e.target.value)}
                autoComplete="off"
              />
              <datalist id={listId}>
                {models.map((m) => (
                  <option key={m} value={m} />
                ))}
              </datalist>
            </>
          )}
        </Field>
        <Field label="Fallback chain" hint="Optional. Used when the target answers 429 or 5xx.">
          {(p) => (
            <Select {...p} value={v.chainId} onChange={(e) => set("chainId", e.target.value)}>
              <option value="">None</option>
              {chains.map((c) => (
                <option key={c.id} value={c.id}>
                  Chain #{c.id} {c.name}
                </option>
              ))}
            </Select>
          )}
        </Field>
      </form>
    </Dialog>
  );
}

export function ChainDialog({
  open,
  onOpenChange,
  servers,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  servers: ModelServer[];
}) {
  const [v, setV] = useState<ChainValues>({ name: "", targets: [newTarget()] });
  const [errors, setErrors] = useState<FormErrors>({});
  const listId = useId();

  const setTarget = (i: number, patch: Partial<ChainValues["targets"][number]>) =>
    setV((p) => ({
      ...p,
      targets: p.targets.map((t, idx) => (idx === i ? { ...t, ...patch } : t)),
    }));
  const addTarget = () => setV((p) => ({ ...p, targets: [...p.targets, newTarget()] }));
  const removeTarget = (i: number) =>
    setV((p) => ({ ...p, targets: p.targets.filter((_, idx) => idx !== i) }));

  const save = useApiMutation(
    () => api("/admin/fallback-chains", { method: "POST", body: toChainPayload(v) }),
    {
      success: `Chain '${v.name.trim()}' added`,
      invalidate: [aliasKeys.chains],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateChain(v);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title="New fallback chain"
      description="Targets are tried in priority order when the first one fails with 429 or 5xx."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="chain-form" loading={save.isPending}>
            Save chain
          </Button>
        </>
      }
    >
      <form id="chain-form" onSubmit={submit} noValidate className="grid gap-4">
        <Field label="Chain name" error={errors.name}>
          {(p) => (
            <Input
              {...p}
              value={v.name}
              onChange={(e) => setV((prev) => ({ ...prev, name: e.target.value }))}
              autoComplete="off"
            />
          )}
        </Field>

        <fieldset className="grid gap-3">
          <legend className="text-caption font-medium text-ink-muted">
            Targets, in priority order
          </legend>
          {errors.targets && (
            <p role="alert" className="text-caption text-down">
              {errors.targets}
            </p>
          )}
          {v.targets.map((t, i) => (
            <div
              key={t.key}
              className="grid gap-2 rounded-control border border-hairline p-3 sm:grid-cols-[1fr_1fr_auto] sm:items-start"
            >
              <Field
                label={`Priority target #${i + 1}: server`}
                error={errors[`target:${i}:backendName`]}
              >
                {(p) => (
                  <Select
                    {...p}
                    value={t.backendName}
                    onChange={(e) => setTarget(i, { backendName: e.target.value })}
                  >
                    <option value="">Choose a server</option>
                    {servers.map((s) => (
                      <option key={s.name} value={s.name}>
                        {serverLabel(s)}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>
              <Field
                label="Model"
                error={errors[`target:${i}:model`]}
                hint={t.model === "*" ? "* matches any model on the server." : undefined}
              >
                {(p) => (
                  <>
                    <Input
                      {...p}
                      className="readout"
                      list={`${listId}-${i}`}
                      value={t.model}
                      onChange={(e) => setTarget(i, { model: e.target.value })}
                      autoComplete="off"
                    />
                    <datalist id={`${listId}-${i}`}>
                      {(servers.find((s) => s.name === t.backendName)?.models ?? []).map((m) => (
                        <option key={m} value={m} />
                      ))}
                    </datalist>
                  </>
                )}
              </Field>
              <FieldAction>
                <div className="flex min-h-9 items-center justify-between gap-2 sm:justify-end">
                  <Checkbox
                    label="Protocol translation"
                    checked={t.translate}
                    onChange={(e) => setTarget(i, { translate: e.target.checked })}
                  />
                  <Button
                    size="icon"
                    variant="ghost"
                    aria-label={`Remove priority target ${i + 1}`}
                    disabled={v.targets.length === 1}
                    onClick={() => removeTarget(i)}
                  >
                    <X aria-hidden />
                  </Button>
                </div>
              </FieldAction>
            </div>
          ))}
          <div>
            <Button size="sm" variant="secondary" onClick={addTarget}>
              <Plus aria-hidden />
              Add target
            </Button>
          </div>
        </fieldset>
      </form>
    </Dialog>
  );
}
