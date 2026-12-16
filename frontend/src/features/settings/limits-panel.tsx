import { useState } from "react";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { type SettingValues, useSaveSetting } from "./controls";
import { Divider } from "./parts";

/**
 * Gateway-wide rate-limit defaults: what a key or project falls back to while its
 * own limit is blank. 0 removes the limit for everyone inheriting it, so this is
 * the one place that can lift the old hardcoded 60 requests/minute.
 */
const LIMIT_FIELDS = [
  {
    key: "DEFAULT_RATE_LIMIT_RPM",
    label: "Default requests per minute",
    fallback: "60",
    max: 10_000_000,
    hint: "Applied to a key or project whose own requests-per-minute limit is blank.",
  },
  {
    key: "DEFAULT_RATE_LIMIT_TPM",
    label: "Default tokens per minute",
    fallback: "0",
    max: 1_000_000_000,
    hint: "0 means no token cap. Counted per key and per project over a rolling minute.",
  },
  {
    key: "DEFAULT_MAX_CONCURRENCY",
    label: "Default concurrent requests",
    fallback: "0",
    max: 100_000,
    hint: "In-flight requests. 0 means no cap; a coding agent streaming all day holds one slot.",
  },
] as const;

export function LimitsPanel({ values }: { values: SettingValues }) {
  return (
    <Panel>
      <PanelHeader
        title="Gateway rate-limit defaults"
        description="What a key or project inherits when its own limit is blank. Per-project and per-key limits are set on the project and its keys."
      />
      <div className="grid gap-5 p-4">
        {LIMIT_FIELDS.map((f, i) => (
          <div key={f.key} className="grid gap-5">
            {i > 0 && <Divider />}
            <LimitNumber
              settingKey={f.key}
              values={values}
              label={f.label}
              hint={f.hint}
              fallback={f.fallback}
              max={f.max}
            />
          </div>
        ))}
      </div>
    </Panel>
  );
}

function LimitNumber({
  settingKey,
  values,
  label,
  hint,
  fallback,
  max,
}: {
  settingKey: string;
  values: SettingValues;
  label: string;
  hint: string;
  fallback: string;
  max: number;
}) {
  const save = useSaveSetting();
  const stored = values.get(settingKey) ?? fallback;
  const [draft, setDraft] = useState(stored);
  const [error, setError] = useState<string | null>(null);
  const commit = () => {
    const n = Number(draft);
    if (draft.trim() === "" || !Number.isInteger(n) || n < 0 || n > max) {
      setError(`Enter a whole number from 0 to ${max}. 0 means unlimited.`);
      return;
    }
    setError(null);
    if (String(n) !== stored) save.mutate({ key: settingKey, value: String(n) });
  };
  const current = Number(stored) === 0 ? "unlimited" : stored;
  return (
    <Field label={label} hint={`${hint} Currently ${current}.`} error={error ?? undefined}>
      {(p) => (
        <Input
          {...p}
          type="number"
          min={0}
          max={max}
          className="readout max-w-32"
          value={draft}
          disabled={save.isPending}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => e.key === "Enter" && commit()}
        />
      )}
    </Field>
  );
}
