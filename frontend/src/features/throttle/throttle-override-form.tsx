import { useQuery } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";
import { type FormEvent, useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/page";
import { Skeleton } from "@/components/ui/skeleton";
import { chainsQuery } from "@/features/aliases/api";
import { useApiMutation } from "@/lib/mutation";
import {
  projectThrottleConfigQuery,
  type ThrottleConfig,
  type ThrottleConfigKey,
  type ThrottleConfigSource,
  type ThrottleEffectiveResponse,
  type ThrottleMode,
  type ThrottleOverrideConfig,
  type ThrottleSettingsResponse,
  throttleSettingsQuery,
  throttleStatusQuery,
  updateProjectThrottleConfig,
  updateThrottleSettings,
} from "./api";

export const THROTTLE_MODE_LABELS: Record<ThrottleMode, string> = {
  off: "Off — pass-through (no throttling)",
  observe: "Observe — score pressure & forecast only",
  queue: "Queue — adaptive limits & priority queue",
  throttle_and_fallback: "Throttle & fallback — queue, then fail over",
};

const INHERIT = "__inherit__";

const DEFAULT_CONFIG: ThrottleConfig = {
  mode: "observe",
  soft_kv_pct: 75,
  hard_kv_pct: 90,
  soft_vram_pct: 80,
  hard_vram_pct: 92,
  soft_util_pct: 85,
  hard_util_pct: 96,
  soft_temp_c: 75,
  hard_temp_c: 85,
  soft_queue_depth: 8,
  hard_queue_depth: 24,
  min_concurrency: 1,
  max_concurrency: 32,
  gradient_shrink: 0.75,
  queue_max_depth: 64,
  queue_timeout_s: 30,
  queue_aging_s: 15,
  forecast_enabled: true,
  forecast_horizon_s: 30,
  seasonal_weight: 0.25,
  allow_model_fallback: false,
  fallback_chain_id: null,
  priority: 5,
  max_simultaneous: 0,
  max_queued: 0,
};

interface NumberFieldDef {
  key: Exclude<
    ThrottleConfigKey,
    "mode" | "forecast_enabled" | "allow_model_fallback" | "fallback_chain_id"
  >;
  label: string;
  min: number;
  max: number;
  step?: number;
  integer?: boolean;
  hint?: string;
}

const THRESHOLD_PAIRS: readonly {
  title: string;
  soft: NumberFieldDef;
  hard: NumberFieldDef;
}[] = [
  {
    title: "KV cache (%)",
    soft: {
      key: "soft_kv_pct",
      label: "KV cache soft (%)",
      min: 0,
      max: 100,
      integer: true,
    },
    hard: {
      key: "hard_kv_pct",
      label: "KV cache hard (%)",
      min: 0,
      max: 100,
      integer: true,
    },
  },
  {
    title: "VRAM (%)",
    soft: { key: "soft_vram_pct", label: "VRAM soft (%)", min: 0, max: 100, integer: true },
    hard: { key: "hard_vram_pct", label: "VRAM hard (%)", min: 0, max: 100, integer: true },
  },
  {
    title: "GPU util (%)",
    soft: { key: "soft_util_pct", label: "Util soft (%)", min: 0, max: 100, integer: true },
    hard: { key: "hard_util_pct", label: "Util hard (%)", min: 0, max: 100, integer: true },
  },
  {
    title: "Temperature (°C)",
    soft: { key: "soft_temp_c", label: "Temp soft (°C)", min: 30, max: 110, integer: true },
    hard: { key: "hard_temp_c", label: "Temp hard (°C)", min: 30, max: 110, integer: true },
  },
  {
    title: "Queue depth",
    soft: {
      key: "soft_queue_depth",
      label: "Queue depth soft",
      min: 0,
      max: 10_000,
      integer: true,
    },
    hard: {
      key: "hard_queue_depth",
      label: "Queue depth hard",
      min: 0,
      max: 10_000,
      integer: true,
    },
  },
];

const ADAPTIVE_FIELDS: readonly NumberFieldDef[] = [
  { key: "min_concurrency", label: "Min concurrency", min: 1, max: 1024, integer: true },
  { key: "max_concurrency", label: "Max concurrency", min: 1, max: 4096, integer: true },
  {
    key: "gradient_shrink",
    label: "Gradient shrink factor",
    min: 0.1,
    max: 0.99,
    step: 0.05,
    hint: "Multiplier applied when pressure crosses soft threshold (0.1–0.99).",
  },
];

const QUEUE_FIELDS: readonly NumberFieldDef[] = [
  { key: "queue_max_depth", label: "Queue max depth", min: 0, max: 10_000, integer: true },
  { key: "queue_timeout_s", label: "Queue timeout (s)", min: 1, max: 600, step: 1 },
  {
    key: "queue_aging_s",
    label: "Queue aging (s)",
    min: 1,
    max: 600,
    step: 1,
    hint: "Time before lower-priority waiters gain priority boost.",
  },
];

const FORECAST_FIELDS: readonly NumberFieldDef[] = [
  { key: "forecast_horizon_s", label: "Forecast horizon (s)", min: 5, max: 300, integer: true },
  {
    key: "seasonal_weight",
    label: "Seasonal baseline weight",
    min: 0,
    max: 1,
    step: 0.05,
    hint: "Blend between short-term trend and historical seasonal pattern (0–1).",
  },
];

const PROJECT_FAIRNESS_FIELDS: readonly NumberFieldDef[] = [
  {
    key: "priority",
    label: "Priority (1–10)",
    min: 1,
    max: 10,
    integer: true,
    hint: "Higher values are dequeued first under contention.",
  },
  {
    key: "max_simultaneous",
    label: "Max simultaneous",
    min: 0,
    max: 4096,
    integer: true,
    hint: "0 means no per-project cap.",
  },
  {
    key: "max_queued",
    label: "Max queued",
    min: 0,
    max: 10_000,
    integer: true,
    hint: "0 means inherit global queue cap.",
  },
];

const GLOBAL_NUMBER_FIELDS: readonly NumberFieldDef[] = [
  ...THRESHOLD_PAIRS.flatMap((p) => [p.soft, p.hard]),
  ...ADAPTIVE_FIELDS,
  ...QUEUE_FIELDS,
  ...FORECAST_FIELDS,
];

const ALL_PROJECT_KEYS: readonly ThrottleConfigKey[] = [
  "mode",
  ...GLOBAL_NUMBER_FIELDS.map((f) => f.key),
  "forecast_enabled",
  "allow_model_fallback",
  "fallback_chain_id",
  ...PROJECT_FAIRNESS_FIELDS.map((f) => f.key),
];

const BOOLEAN_KEYS = new Set<ThrottleConfigKey>(["forecast_enabled", "allow_model_fallback"]);

type DraftState = Record<ThrottleConfigKey, string>;

function emptyDraft(scope: "global" | "project"): DraftState {
  const base: Record<ThrottleConfigKey, string> = {
    mode: scope === "project" ? INHERIT : DEFAULT_CONFIG.mode,
    soft_kv_pct: "",
    hard_kv_pct: "",
    soft_vram_pct: "",
    hard_vram_pct: "",
    soft_util_pct: "",
    hard_util_pct: "",
    soft_temp_c: "",
    hard_temp_c: "",
    soft_queue_depth: "",
    hard_queue_depth: "",
    min_concurrency: "",
    max_concurrency: "",
    gradient_shrink: "",
    queue_max_depth: "",
    queue_timeout_s: "",
    queue_aging_s: "",
    forecast_enabled: scope === "project" ? INHERIT : String(DEFAULT_CONFIG.forecast_enabled),
    forecast_horizon_s: "",
    seasonal_weight: "",
    allow_model_fallback:
      scope === "project" ? INHERIT : String(DEFAULT_CONFIG.allow_model_fallback),
    fallback_chain_id: scope === "project" ? INHERIT : "",
    priority: "",
    max_simultaneous: "",
    max_queued: "",
  };
  return base;
}

function mergeWithDefaults(partial: Partial<ThrottleConfig> | undefined): ThrottleConfig {
  return { ...DEFAULT_CONFIG, ...(partial ?? {}) };
}

function draftFromConfig(
  scope: "global" | "project",
  source: Partial<ThrottleConfig> | ThrottleOverrideConfig | null | undefined,
  fallbackMode?: ThrottleMode,
): DraftState {
  const next = emptyDraft(scope);
  if (scope === "global") {
    const merged = mergeWithDefaults(source as Partial<ThrottleConfig> | undefined);
    if (fallbackMode && !(source && "mode" in source && source.mode)) {
      merged.mode = fallbackMode;
    }
    for (const key of ALL_PROJECT_KEYS) {
      const val = merged[key];
      if (val === null || val === undefined) {
        next[key] = "";
      } else {
        next[key] = String(val);
      }
    }
    return next;
  }

  if (!source) return next;
  for (const key of ALL_PROJECT_KEYS) {
    const val = (source as ThrottleOverrideConfig)[key];
    if (val === null || val === undefined || val === "") continue;
    if (BOOLEAN_KEYS.has(key)) {
      next[key] = val === true || val === "true" ? "true" : "false";
    } else {
      next[key] = String(val);
    }
  }
  return next;
}

function isFieldOverridden(key: ThrottleConfigKey, value: string): boolean {
  if (key === "mode" || BOOLEAN_KEYS.has(key) || key === "fallback_chain_id") {
    return value !== "" && value !== INHERIT;
  }
  return value.trim() !== "";
}

function validateNumberField(
  def: NumberFieldDef,
  rawValue: string,
  required: boolean,
): { value?: number; error?: string } {
  const trimmed = rawValue.trim();
  if (!trimmed) {
    return required ? { error: `${def.label} is required.` } : {};
  }
  const n = Number(trimmed);
  if (!Number.isFinite(n) || (def.integer && !Number.isInteger(n)) || n < def.min || n > def.max) {
    const kind = def.integer ? "a whole number" : "a number";
    return { error: `${def.label} must be ${kind} between ${def.min} and ${def.max}.` };
  }
  return { value: n };
}

function buildPayload(
  draft: DraftState,
  scope: "global" | "project",
  inherited: ThrottleConfig,
): { config: ThrottleOverrideConfig | null; error?: string } {
  const out: ThrottleOverrideConfig = {};
  const isGlobal = scope === "global";

  if (draft.mode && draft.mode !== INHERIT) {
    out.mode = draft.mode as ThrottleMode;
  }
  for (const key of ["forecast_enabled", "allow_model_fallback"] as const) {
    if (draft[key] && draft[key] !== INHERIT) {
      out[key] = draft[key] === "true";
    }
  }
  if (draft.fallback_chain_id !== INHERIT) {
    const raw = draft.fallback_chain_id.trim();
    if (raw === "") {
      if (isGlobal) out.fallback_chain_id = null;
    } else {
      const id = Number(raw);
      if (!Number.isInteger(id) || id < 1) {
        return { config: null, error: "Fallback chain must be a valid chain selection." };
      }
      out.fallback_chain_id = id;
    }
  }

  const numberDefs = isGlobal
    ? GLOBAL_NUMBER_FIELDS
    : [...GLOBAL_NUMBER_FIELDS, ...PROJECT_FAIRNESS_FIELDS];

  const effectiveNumbers: Partial<Record<ThrottleConfigKey, number>> = {};
  for (const def of numberDefs) {
    const res = validateNumberField(def, draft[def.key], isGlobal);
    if (res.error) return { config: null, error: res.error };
    if (res.value !== undefined) {
      out[def.key] = res.value;
      effectiveNumbers[def.key] = res.value;
    } else {
      effectiveNumbers[def.key] = Number(inherited[def.key]);
    }
  }

  for (const pair of THRESHOLD_PAIRS) {
    const softVal = effectiveNumbers[pair.soft.key];
    const hardVal = effectiveNumbers[pair.hard.key];
    if (softVal !== undefined && hardVal !== undefined && softVal > hardVal) {
      return {
        config: null,
        error: `${pair.soft.label} (${softVal}) cannot exceed ${pair.hard.label} (${hardVal}).`,
      };
    }
  }

  const minC = effectiveNumbers.min_concurrency;
  const maxC = effectiveNumbers.max_concurrency;
  if (minC !== undefined && maxC !== undefined && minC > maxC) {
    return {
      config: null,
      error: `Min concurrency (${minC}) cannot exceed max concurrency (${maxC}).`,
    };
  }

  if (!isGlobal) {
    return { config: Object.keys(out).length > 0 ? out : null };
  }
  return { config: out };
}

function SectionHeading({ title, description }: { title: string; description?: string }) {
  return (
    <div className="border-b border-hairline pb-1.5">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">{title}</h3>
      {description && <p className="mt-0.5 text-caption text-ink-faint">{description}</p>}
    </div>
  );
}

function LabelWithSource({
  label,
  showMeta,
  overridden,
  source,
  onInherit,
  disabled,
}: {
  label: string;
  showMeta: boolean;
  overridden: boolean;
  source: ThrottleConfigSource;
  onInherit?: () => void;
  disabled?: boolean;
}) {
  if (!showMeta) return <span>{label}</span>;
  const badgeSource: ThrottleConfigSource = overridden ? "project" : source;
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      <span>{label}</span>
      <Badge tone={badgeSource === "project" ? "ok" : "neutral"}>{badgeSource}</Badge>
      {overridden && onInherit && (
        <button
          type="button"
          disabled={disabled}
          onClick={onInherit}
          className="text-micro font-medium text-accent-fg underline-offset-2 hover:underline disabled:opacity-50"
        >
          Inherit
        </button>
      )}
    </span>
  );
}

export interface ThrottleOverrideFormProps {
  scope: "global" | "project";
  /** Required when scope === "project". */
  targetId?: string;
  onSaved?: () => void;
  readOnly?: boolean;
}

/**
 * Reusable editor for global adaptive throttling defaults or per-project overrides.
 * In project scope, blank / "__inherit__" fields inherit from global settings.
 */
export function ThrottleOverrideForm({
  scope,
  targetId = "",
  onSaved,
  readOnly = false,
}: ThrottleOverrideFormProps) {
  const isProject = scope === "project";
  const settingsQ = useQuery({ ...throttleSettingsQuery, enabled: !isProject });
  const projectQ = useQuery({
    ...projectThrottleConfigQuery(targetId),
    enabled: isProject && Boolean(targetId),
  });
  const chainsQ = useQuery(chainsQuery);

  const [draft, setDraft] = useState<DraftState>(() => emptyDraft(scope));
  const [error, setError] = useState<string>();

  const query = isProject ? projectQ : settingsQ;

  useEffect(() => {
    if (isProject) {
      if (!projectQ.data) return;
      setDraft(draftFromConfig("project", projectQ.data.project));
      setError(undefined);
    } else {
      if (!settingsQ.data) return;
      setDraft(draftFromConfig("global", settingsQ.data.config, settingsQ.data.mode));
      setError(undefined);
    }
  }, [isProject, projectQ.data, settingsQ.data]);

  const invalidateKeys = useMemo(
    () =>
      isProject
        ? [projectThrottleConfigQuery(targetId).queryKey, throttleStatusQuery.queryKey]
        : [
            throttleSettingsQuery.queryKey,
            throttleStatusQuery.queryKey,
            ["throttle", "project-config"],
          ],
    [isProject, targetId],
  );

  const saveMut = useApiMutation<
    ThrottleOverrideConfig | null,
    ThrottleEffectiveResponse | ThrottleSettingsResponse
  >(
    (config) =>
      isProject
        ? updateProjectThrottleConfig(targetId, config)
        : updateThrottleSettings(config ?? {}),
    {
      success: (_res, config) =>
        isProject
          ? config === null
            ? "Reset project throttling overrides to inherit."
            : "Saved project throttling overrides."
          : "Saved global throttling settings.",
      invalidate: invalidateKeys,
      onSuccess: () => onSaved?.(),
    },
  );

  if (query.isPending) {
    return (
      <div className="grid gap-3 py-2">
        <Skeleton className="h-9 w-full" />
        <div className="grid gap-3 md:grid-cols-2 lg:grid-cols-3">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-14 w-full" />
        </div>
      </div>
    );
  }

  if (query.isError || !query.data) {
    return (
      <p role="alert" className="py-4 text-sm text-down">
        {query.error instanceof Error
          ? query.error.message
          : "Unable to load throttling configuration."}
      </p>
    );
  }

  const inherited = isProject
    ? mergeWithDefaults(projectQ.data?.global)
    : mergeWithDefaults(settingsQ.data?.config);
  const sources = isProject ? projectQ.data?.sources : undefined;
  const savedOverrides = isProject ? projectQ.data?.project : null;

  const hasSavedOverrides =
    isProject &&
    savedOverrides != null &&
    ALL_PROJECT_KEYS.some((k) => {
      const v = savedOverrides[k];
      return v !== null && v !== undefined && v !== "";
    });
  const hasDraftOverrides =
    isProject && ALL_PROJECT_KEYS.some((k) => isFieldOverridden(k, draft[k]));

  const chains = chainsQ.data ?? [];
  const disabled = readOnly || saveMut.isPending;

  const chainLabel = (id: number | null | undefined) => {
    if (id == null) return "none";
    const found = chains.find((c) => c.id === id);
    return found ? `#${found.id} ${found.name}` : `#${id}`;
  };

  const resetField = (key: ThrottleConfigKey) => {
    setDraft((d) => ({
      ...d,
      [key]: key === "mode" || BOOLEAN_KEYS.has(key) || key === "fallback_chain_id" ? INHERIT : "",
    }));
  };

  function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const { config, error: err } = buildPayload(draft, scope, inherited);
    if (err) {
      setError(err);
      return;
    }
    setError(undefined);
    saveMut.mutate(config);
  }

  function renderNumberField(def: NumberFieldDef) {
    const inheritedVal = inherited[def.key];
    const overridden = isProject && isFieldOverridden(def.key, draft[def.key]);
    const src: ThrottleConfigSource = sources?.[def.key] === "project" ? "project" : "global";
    return (
      <Field
        key={def.key}
        label={
          <LabelWithSource
            label={def.label}
            showMeta={isProject}
            overridden={overridden}
            source={src}
            disabled={disabled}
            onInherit={() => resetField(def.key)}
          />
        }
        hint={
          isProject
            ? `Inherits: ${inheritedVal} (${def.min}–${def.max})${def.hint ? ` · ${def.hint}` : ""}`
            : def.hint
        }
      >
        {(p) => (
          <Input
            {...p}
            type="number"
            min={def.min}
            max={def.max}
            step={def.step ?? (def.integer ? 1 : "any")}
            className="readout"
            disabled={disabled}
            placeholder={isProject ? String(inheritedVal) : undefined}
            value={draft[def.key]}
            onChange={(e) => setDraft((d) => ({ ...d, [def.key]: e.target.value }))}
          />
        )}
      </Field>
    );
  }

  function renderBooleanField(
    key: "forecast_enabled" | "allow_model_fallback",
    label: string,
    description: string,
  ) {
    if (!isProject) {
      return (
        <Switch
          checked={draft[key] === "true"}
          disabled={disabled}
          label={label}
          description={description}
          onCheckedChange={(v) => setDraft((d) => ({ ...d, [key]: String(v) }))}
        />
      );
    }
    const inheritedVal = Boolean(inherited[key]);
    const overridden = isFieldOverridden(key, draft[key]);
    const src: ThrottleConfigSource = sources?.[key] === "project" ? "project" : "global";
    return (
      <Field
        label={
          <LabelWithSource
            label={label}
            showMeta
            overridden={overridden}
            source={src}
            disabled={disabled}
            onInherit={() => resetField(key)}
          />
        }
        hint={`Inherits: ${inheritedVal ? "Enabled" : "Disabled"} · ${description}`}
      >
        {(p) => (
          <Select
            {...p}
            disabled={disabled}
            value={draft[key]}
            onChange={(e) => setDraft((d) => ({ ...d, [key]: e.target.value }))}
          >
            <option value={INHERIT}>{`Inherit (${inheritedVal ? "Enabled" : "Disabled"})`}</option>
            <option value="true">Enabled</option>
            <option value="false">Disabled</option>
          </Select>
        )}
      </Field>
    );
  }

  const modeOverridden = isProject && isFieldOverridden("mode", draft.mode);
  const modeSrc: ThrottleConfigSource = sources?.mode === "project" ? "project" : "global";
  const chainOverridden =
    isProject && isFieldOverridden("fallback_chain_id", draft.fallback_chain_id);
  const chainSrc: ThrottleConfigSource =
    sources?.fallback_chain_id === "project" ? "project" : "global";
  const currentChainId =
    draft.fallback_chain_id && draft.fallback_chain_id !== INHERIT
      ? Number(draft.fallback_chain_id)
      : null;
  const hasUnknownCurrentChain =
    currentChainId !== null && !chains.some((c) => c.id === currentChainId);

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      {isProject && (
        <p className="text-caption text-ink-muted">
          Leave any field set to <span className="font-medium text-ink">Inherit</span> or blank to
          use the global value. Badges indicate whether each setting comes from{" "}
          <span className="font-medium text-ink">project</span> or{" "}
          <span className="font-medium text-ink">global</span>.
        </p>
      )}

      <div className="space-y-3">
        <SectionHeading title="Operating mode" />
        <Field
          label={
            <LabelWithSource
              label="Throttle mode"
              showMeta={isProject}
              overridden={modeOverridden}
              source={modeSrc}
              disabled={disabled}
              onInherit={() => resetField("mode")}
            />
          }
          hint={isProject ? `Inherits: ${inherited.mode}` : undefined}
        >
          {(p) => (
            <Select
              {...p}
              disabled={disabled}
              value={draft.mode}
              onChange={(e) => setDraft((d) => ({ ...d, mode: e.target.value }))}
            >
              {isProject && <option value={INHERIT}>{`Inherit (${inherited.mode})`}</option>}
              {(Object.keys(THROTTLE_MODE_LABELS) as ThrottleMode[]).map((k) => (
                <option key={k} value={k}>
                  {THROTTLE_MODE_LABELS[k]}
                </option>
              ))}
            </Select>
          )}
        </Field>
      </div>

      <div className="space-y-3">
        <SectionHeading
          title="Pressure thresholds (soft / hard)"
          description="Soft thresholds start shedding concurrency; hard thresholds trigger queueing or fallback."
        />
        <div className="grid gap-4 md:grid-cols-2">
          {THRESHOLD_PAIRS.flatMap((pair) => [
            renderNumberField(pair.soft),
            renderNumberField(pair.hard),
          ])}
        </div>
      </div>

      <div className="space-y-3">
        <SectionHeading title="Adaptive concurrency" />
        <div className="grid gap-4 md:grid-cols-3">
          {ADAPTIVE_FIELDS.map((def) => renderNumberField(def))}
        </div>
      </div>

      <div className="space-y-3">
        <SectionHeading title="Queueing" />
        <div className="grid gap-4 md:grid-cols-3">
          {QUEUE_FIELDS.map((def) => renderNumberField(def))}
        </div>
      </div>

      <div className="space-y-3">
        <SectionHeading title="Forecasting & seasonality" />
        <div className="grid gap-4 md:grid-cols-2">
          <div className="md:col-span-2">
            {renderBooleanField(
              "forecast_enabled",
              "Enable pressure forecasting",
              "Project short-horizon KV, VRAM, and GPU utilization before congestion hits.",
            )}
          </div>
          {FORECAST_FIELDS.map((def) => renderNumberField(def))}
        </div>
      </div>

      <div className="space-y-3">
        <SectionHeading title="Fallback" />
        <div className="grid gap-4 md:grid-cols-2">
          {renderBooleanField(
            "allow_model_fallback",
            "Allow model fallback",
            "Permit overflow requests to route to the configured fallback chain when hard limits persist.",
          )}
          <Field
            label={
              <LabelWithSource
                label="Fallback chain"
                showMeta={isProject}
                overridden={chainOverridden}
                source={chainSrc}
                disabled={disabled}
                onInherit={() => resetField("fallback_chain_id")}
              />
            }
            hint={isProject ? `Inherits: ${chainLabel(inherited.fallback_chain_id)}` : undefined}
          >
            {(p) => (
              <Select
                {...p}
                disabled={disabled}
                value={draft.fallback_chain_id}
                onChange={(e) => setDraft((d) => ({ ...d, fallback_chain_id: e.target.value }))}
              >
                {isProject ? (
                  <option value={INHERIT}>
                    {`Inherit (${chainLabel(inherited.fallback_chain_id)})`}
                  </option>
                ) : (
                  <option value="">None</option>
                )}
                {hasUnknownCurrentChain && currentChainId !== null && (
                  <option value={String(currentChainId)}>{`#${currentChainId}`}</option>
                )}
                {chains.map((chain) => (
                  <option key={chain.id} value={String(chain.id)}>
                    {`#${chain.id} — ${chain.name}`}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>
      </div>

      {isProject && (
        <div className="space-y-3">
          <SectionHeading
            title="Project priority & fairness"
            description="Controls scheduling priority and concurrency caps for this project."
          />
          <div className="grid gap-4 md:grid-cols-3">
            {PROJECT_FAIRNESS_FIELDS.map((def) => renderNumberField(def))}
          </div>
        </div>
      )}

      {error && (
        <p role="alert" className="text-caption text-down">
          {error}
        </p>
      )}

      {!readOnly && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-4">
          {isProject ? (
            <Button
              type="button"
              variant="ghost"
              disabled={(!hasSavedOverrides && !hasDraftOverrides) || saveMut.isPending}
              loading={saveMut.isPending && saveMut.variables === null}
              onClick={() => {
                setError(undefined);
                saveMut.mutate(null);
              }}
            >
              <RotateCcw className="size-3.5" aria-hidden />
              Reset all to inherit
            </Button>
          ) : (
            <span className="text-caption text-ink-faint">
              Applies to all projects without explicit overrides.
            </span>
          )}
          <Button
            type="submit"
            variant="primary"
            loading={saveMut.isPending && saveMut.variables !== null}
          >
            {isProject ? "Save overrides" : "Save throttle settings"}
          </Button>
        </div>
      )}
    </form>
  );
}
