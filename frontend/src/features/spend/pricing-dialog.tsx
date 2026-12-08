import { type FormEvent, useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import type { ModelServer } from "@/features/servers/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { type ModelPricing, spendKeys } from "./api";
import {
  EMPTY_PRICING,
  type FormErrors,
  fmt4,
  fmtRate,
  PROVIDERS,
  type PricingValues,
  parseRate,
  per1k,
  SAMPLE_INPUT_TOKENS,
  SAMPLE_OUTPUT_TOKENS,
  sampleCost,
  validatePricing,
} from "./logic";

const PROVIDER_LABEL: Record<string, string> = { "*": "Any provider (*)" };

/** Create (POST, model + provider) or override (PUT by id). */
export function PricingDialog({
  open,
  onOpenChange,
  editing,
  servers,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  editing?: ModelPricing;
  servers: ModelServer[];
}) {
  const mode = editing ? "edit" : "create";
  const [v, setV] = useState<PricingValues>(
    editing
      ? {
          model: editing.model,
          provider: editing.provider,
          input: String(editing.input_cost_per_1m),
          output: String(editing.output_cost_per_1m),
          cached:
            editing.cached_input_cost_per_1m == null
              ? ""
              : String(editing.cached_input_cost_per_1m),
          description: editing.description ?? "",
        }
      : EMPTY_PRICING,
  );
  const [errors, setErrors] = useState<FormErrors>({});
  const listId = useId();
  const set = <K extends keyof PricingValues>(k: K, val: PricingValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));

  const providers = [...new Set([...PROVIDERS, ...servers.map((s) => s.backend_type)])];
  const inputRate = parseRate(v.input);
  const outputRate = parseRate(v.output);
  const estimate =
    inputRate != null && outputRate != null && !Number.isNaN(inputRate) && !Number.isNaN(outputRate)
      ? sampleCost(inputRate, outputRate)
      : null;

  const save = useApiMutation(
    () => {
      const body = {
        input_cost_per_1m: inputRate ?? 0,
        output_cost_per_1m: outputRate ?? 0,
        cached_input_cost_per_1m: parseRate(v.cached),
        description: v.description.trim() || null,
      };
      return mode === "create"
        ? api<ModelPricing>("/admin/pricing", {
            method: "POST",
            body: { ...body, model: v.model.trim(), provider: v.provider },
          })
        : api<ModelPricing>(`/admin/pricing/${editing?.id}`, { method: "PUT", body });
    },
    {
      success:
        mode === "create" ? `Rate saved for ${v.model.trim()}` : `Rate updated for ${v.model}`,
      invalidate: [spendKeys.pricing],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validatePricing(v, mode);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title={mode === "create" ? "Add or override a rate" : `Edit rate for ${editing?.model}`}
      description="Prices are USD per 1,000,000 tokens. A manual rate for the same model and provider replaces the catalog rate."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="pricing-form" loading={save.isPending}>
            Save rate
          </Button>
        </>
      }
    >
      <form id="pricing-form" onSubmit={submit} noValidate className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Model" error={errors.model}>
            {(p) => (
              <>
                <Input
                  {...p}
                  className="readout"
                  list={listId}
                  value={v.model}
                  disabled={mode === "edit"}
                  onChange={(e) => set("model", e.target.value)}
                  autoComplete="off"
                />
                <datalist id={listId}>
                  {servers
                    .flatMap((s) => s.models)
                    .map((m) => (
                      <option key={m} value={m} />
                    ))}
                </datalist>
              </>
            )}
          </Field>
          <Field
            label="Provider"
            hint={mode === "edit" ? "Fixed for an existing rate." : undefined}
          >
            {(p) => (
              <Select
                {...p}
                value={v.provider}
                disabled={mode === "edit"}
                onChange={(e) => set("provider", e.target.value)}
              >
                {providers.map((pv) => (
                  <option key={pv} value={pv}>
                    {PROVIDER_LABEL[pv] ?? pv}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>

        {servers.length > 0 && (
          <div className="rounded-control border border-hairline bg-inset p-3">
            <p className="sign mb-2 text-ink-muted">Connected servers</p>
            <ul className="grid gap-1 text-caption">
              {servers.map((s) => (
                <li key={s.name} className="flex flex-wrap gap-x-2">
                  <span className="font-semibold text-ink">{s.name}</span>
                  <span className="readout text-ink-muted">{s.backend_type}</span>
                  <span className="readout text-ink-faint">
                    {s.models.slice(0, 6).join(", ") || "no models synced"}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}

        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="Input, USD per 1M tokens"
            error={errors.input}
            hint={
              inputRate != null && !Number.isNaN(inputRate)
                ? `≈ ${fmtRate(per1k(inputRate))} per 1K`
                : undefined
            }
          >
            {(p) => (
              <Input
                {...p}
                type="number"
                min={0}
                step="any"
                className="readout"
                value={v.input}
                onChange={(e) => set("input", e.target.value)}
              />
            )}
          </Field>
          <Field
            label="Output, USD per 1M tokens"
            error={errors.output}
            hint={
              outputRate != null && !Number.isNaN(outputRate)
                ? `≈ ${fmtRate(per1k(outputRate))} per 1K`
                : undefined
            }
          >
            {(p) => (
              <Input
                {...p}
                type="number"
                min={0}
                step="any"
                className="readout"
                value={v.output}
                onChange={(e) => set("output", e.target.value)}
              />
            )}
          </Field>
        </div>

        <Field
          label="Cached input, USD per 1M tokens"
          error={errors.cached}
          hint="Optional. Leave blank when the provider does not discount cached input."
        >
          {(p) => (
            <Input
              {...p}
              type="number"
              min={0}
              step="any"
              className="readout"
              value={v.cached}
              onChange={(e) => set("cached", e.target.value)}
            />
          )}
        </Field>

        <Field label="Notes" hint="Optional.">
          {(p) => (
            <Textarea
              {...p}
              rows={2}
              value={v.description}
              onChange={(e) => set("description", e.target.value)}
            />
          )}
        </Field>

        <p
          className="readout rounded-control bg-inset px-3 py-2 text-caption text-ink-muted"
          aria-live="polite"
        >
          Sample: {SAMPLE_INPUT_TOKENS.toLocaleString()} prompt +{" "}
          {SAMPLE_OUTPUT_TOKENS.toLocaleString()} output tokens ={" "}
          <span className="font-semibold text-ink">{estimate == null ? "—" : fmt4(estimate)}</span>
        </p>
      </form>
    </Dialog>
  );
}
