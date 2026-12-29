import { useQuery } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";
import { type FormEvent, useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/page";
import { Skeleton } from "@/components/ui/skeleton";
import { useApiMutation } from "@/lib/mutation";
import {
  type ContextConfigSource,
  type ContextEffectiveConfig,
  type ContextEffectiveResponse,
  type ContextMode,
  type ContextOverrideConfig,
  type ContextOverrideKey,
  contextOverridesQuery,
  keyContextConfigQuery,
  projectContextConfigQuery,
  updateKeyContextConfig,
  updateProjectContextConfig,
} from "./api";

export const CONTEXT_MODE_LABELS: Record<ContextMode, string> = {
  off: "Off — pass-through (no mutation)",
  observe: "Observe — track tokens, utilization & forks only",
  clear_tools: "Clear tools — archive stale tool outputs (no LLM call)",
  compact: "Compact — tool clearing + epoch-pinned summaries",
  hybrid: "Hybrid — compaction + tail-appended memory retrieval",
};

export const CONTEXT_NON_GLOBAL_MODE_LABELS: Record<ContextMode, string> = {
  off: "Off — inherit from lower layers",
  observe: "Observe — track tokens, utilization & forks only",
  clear_tools: "Clear tools — archive stale tool outputs (no LLM call)",
  compact: "Compact — tool clearing + epoch-pinned summaries",
  hybrid: "Hybrid — compaction + tail-appended memory retrieval",
};

const INHERIT = "__inherit__";

const ALL_OVERRIDE_KEYS: readonly ContextOverrideKey[] = [
  "mode",
  "isolate_agents",
  "tokenize_enabled",
  "bg_summary_pct",
  "compact_trigger_pct",
  "target_pct",
  "keep_recent_turns",
  "keep_recent_tool_pairs",
  "blob_min_bytes",
  "summary_model",
  "embedding_model",
];

interface NumberFieldDef {
  key:
    | "bg_summary_pct"
    | "compact_trigger_pct"
    | "target_pct"
    | "keep_recent_turns"
    | "keep_recent_tool_pairs"
    | "blob_min_bytes";
  label: string;
  min: number;
  max: number;
}

const NUMBER_FIELDS: readonly NumberFieldDef[] = [
  { key: "bg_summary_pct", label: "Background summary threshold (%)", min: 20, max: 95 },
  { key: "compact_trigger_pct", label: "Compaction trigger (%)", min: 30, max: 95 },
  { key: "target_pct", label: "Target utilization (%)", min: 10, max: 90 },
  { key: "keep_recent_turns", label: "Keep recent turns on compact", min: 2, max: 128 },
  { key: "keep_recent_tool_pairs", label: "Keep recent tool pairs", min: 1, max: 64 },
  { key: "blob_min_bytes", label: "Min tool output bytes to archive", min: 256, max: 1048576 },
];

type DraftState = Record<ContextOverrideKey, string>;

function emptyDraft(): DraftState {
  return {
    mode: INHERIT,
    isolate_agents: INHERIT,
    tokenize_enabled: INHERIT,
    bg_summary_pct: "",
    compact_trigger_pct: "",
    target_pct: "",
    keep_recent_turns: "",
    keep_recent_tool_pairs: "",
    blob_min_bytes: "",
    summary_model: "",
    embedding_model: "",
  };
}

function draftFromOverrides(overrides: ContextOverrideConfig | null | undefined): DraftState {
  const next = emptyDraft();
  if (!overrides) return next;
  for (const key of ALL_OVERRIDE_KEYS) {
    const val = overrides[key];
    if (val === null || val === undefined || val === "") continue;
    if (key === "mode") {
      next[key] = String(val);
    } else if (key === "isolate_agents" || key === "tokenize_enabled") {
      next[key] = val === true || val === "true" ? "true" : "false";
    } else {
      next[key] = String(val);
    }
  }
  return next;
}

function buildPayload(draft: DraftState): { config: ContextOverrideConfig | null; error?: string } {
  const out: ContextOverrideConfig = {};
  if (draft.mode && draft.mode !== INHERIT) {
    out.mode = draft.mode as ContextMode;
  }
  if (draft.isolate_agents && draft.isolate_agents !== INHERIT) {
    out.isolate_agents = draft.isolate_agents === "true";
  }
  if (draft.tokenize_enabled && draft.tokenize_enabled !== INHERIT) {
    out.tokenize_enabled = draft.tokenize_enabled === "true";
  }
  for (const def of NUMBER_FIELDS) {
    const raw = draft[def.key].trim();
    if (!raw) continue;
    const n = Number(raw);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < def.min || n > def.max) {
      return {
        config: null,
        error: `${def.label} must be a whole number between ${def.min} and ${def.max}.`,
      };
    }
    out[def.key] = n;
  }
  const summaryModel = draft.summary_model.trim();
  if (summaryModel) out.summary_model = summaryModel;
  const embeddingModel = draft.embedding_model.trim();
  if (embeddingModel) out.embedding_model = embeddingModel;

  return { config: Object.keys(out).length > 0 ? out : null };
}

function isFieldSet(key: ContextOverrideKey, value: string): boolean {
  if (key === "mode" || key === "isolate_agents" || key === "tokenize_enabled") {
    return value !== "" && value !== INHERIT;
  }
  return value.trim() !== "";
}

function resolveInherited(
  data: ContextEffectiveResponse,
  scope: "project" | "key",
): ContextEffectiveConfig {
  if (scope === "project") return data.global;
  const merged: ContextEffectiveConfig = { ...data.global };
  const target = merged as unknown as Record<string, unknown>;
  for (const key of ALL_OVERRIDE_KEYS) {
    const val = data.project?.[key];
    if (val !== null && val !== undefined && val !== "") {
      target[key] = val;
    }
  }
  return merged;
}

function sourceBadge(
  key: ContextOverrideKey,
  draftVal: string,
  scope: "project" | "key",
  sources?: Partial<Record<ContextOverrideKey, ContextConfigSource>>,
): { label: string; tone: "neutral" | "accent" | "ok" | "warn" } {
  if (isFieldSet(key, draftVal)) {
    return { label: scope, tone: scope === "key" ? "accent" : "ok" };
  }
  const raw = sources?.[key];
  if (raw && raw !== scope) {
    if (raw === "legacy_policy") return { label: "legacy", tone: "neutral" };
    if (raw === "project") return { label: "project", tone: "ok" };
    if (raw === "api_key" || raw === "key") return { label: "api_key", tone: "accent" };
    if (raw === "user" || raw === "agent") return { label: raw, tone: "warn" };
    return { label: raw, tone: "neutral" };
  }
  return { label: scope === "key" ? "inherited" : "global", tone: "neutral" };
}

function LabelWithSource({
  label,
  source,
}: {
  label: string;
  source: { label: string; tone: "neutral" | "accent" | "ok" | "warn" };
}) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      <span>{label}</span>
      <Badge tone={source.tone}>{source.label}</Badge>
    </span>
  );
}

export interface ContextOverrideFormProps {
  scope: "project" | "key";
  /** owner_id for project scope, or API key prefix for key scope. */
  targetId: string;
  onSaved?: () => void;
  readOnly?: boolean;
}

/**
 * Reusable override editor for per-project or per-API-key context manager settings.
 * Blank / "__inherit__" fields are omitted so values inherit from parent scope.
 */
export function ContextOverrideForm({
  scope,
  targetId,
  onSaved,
  readOnly = false,
}: ContextOverrideFormProps) {
  const query = useQuery(
    scope === "project" ? projectContextConfigQuery(targetId) : keyContextConfigQuery(targetId),
  );
  const [draft, setDraft] = useState<DraftState>(emptyDraft);
  const [error, setError] = useState<string>();

  useEffect(() => {
    if (!query.data) return;
    const saved = scope === "project" ? query.data.project : query.data.key;
    setDraft(draftFromOverrides(saved));
    setError(undefined);
  }, [query.data, scope]);

  const invalidateKeys = useMemo(
    () =>
      scope === "project"
        ? [
            projectContextConfigQuery(targetId).queryKey,
            contextOverridesQuery.queryKey,
            ["context", "key-config"],
          ]
        : [keyContextConfigQuery(targetId).queryKey, contextOverridesQuery.queryKey],
    [scope, targetId],
  );

  const saveMut = useApiMutation(
    (config: ContextOverrideConfig | null) =>
      scope === "project"
        ? updateProjectContextConfig(targetId, config)
        : updateKeyContextConfig(targetId, config),
    {
      success: (_res, config) =>
        config === null
          ? `Reset ${scope} context overrides to inherit.`
          : `Saved ${scope} context overrides.`,
      invalidate: invalidateKeys,
      onSuccess: () => onSaved?.(),
    },
  );

  if (query.isPending) {
    return (
      <div className="grid gap-3 py-2">
        <Skeleton className="h-9 w-full" />
        <div className="grid gap-3 md:grid-cols-2">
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
          : "Unable to load context override settings."}
      </p>
    );
  }

  const data = query.data;
  const savedOverrides = scope === "project" ? data.project : data.key;
  const inherited = resolveInherited(data, scope);
  const sources = data.sources;
  const hasSavedOverrides =
    savedOverrides != null &&
    ALL_OVERRIDE_KEYS.some((k) => {
      const v = savedOverrides[k];
      return v !== null && v !== undefined && v !== "";
    });
  const hasDraftOverrides = ALL_OVERRIDE_KEYS.some((k) => isFieldSet(k, draft[k]));
  const parentLabel = scope === "key" ? "project / global" : "global";

  function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const { config, error: err } = buildPayload(draft);
    if (err) {
      setError(err);
      return;
    }
    setError(undefined);
    saveMut.mutate(config);
  }

  function handleResetAll() {
    setError(undefined);
    saveMut.mutate(null);
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <p className="text-caption text-ink-muted">
        Leave any field set to <span className="font-medium text-ink">Inherit</span> or blank — or
        set mode to <span className="font-medium text-ink">off</span> — to inherit from the{" "}
        {parentLabel} layer. Only global <span className="readout font-medium text-ink">off</span>{" "}
        disables context management. Badges show which level supplies each setting.
      </p>

      <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
        <div className="md:col-span-2 lg:col-span-3">
          <Field
            label={
              <LabelWithSource
                label="Mode"
                source={sourceBadge("mode", draft.mode, scope, sources)}
              />
            }
            hint={`Effective inherited value: ${inherited.mode}`}
          >
            {(p) => (
              <Select
                {...p}
                disabled={readOnly || saveMut.isPending}
                value={draft.mode}
                onChange={(e) => setDraft((d) => ({ ...d, mode: e.target.value }))}
              >
                <option value={INHERIT}>{`Inherit (${inherited.mode})`}</option>
                {(Object.keys(CONTEXT_NON_GLOBAL_MODE_LABELS) as ContextMode[]).map((k) => (
                  <option key={k} value={k}>
                    {CONTEXT_NON_GLOBAL_MODE_LABELS[k]}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>

        <Field
          label={
            <LabelWithSource
              label="Isolate agents"
              source={sourceBadge("isolate_agents", draft.isolate_agents, scope, sources)}
            />
          }
          hint={`Inherits: ${inherited.isolate_agents ? "Yes" : "No"}`}
        >
          {(p) => (
            <Select
              {...p}
              disabled={readOnly || saveMut.isPending}
              value={draft.isolate_agents}
              onChange={(e) => setDraft((d) => ({ ...d, isolate_agents: e.target.value }))}
            >
              <option value={INHERIT}>
                {`Inherit (${inherited.isolate_agents ? "Yes" : "No"})`}
              </option>
              <option value="true">Yes — separate context per agent</option>
              <option value="false">No — share context across agents</option>
            </Select>
          )}
        </Field>

        <Field
          label={
            <LabelWithSource
              label="Use upstream /tokenize"
              source={sourceBadge("tokenize_enabled", draft.tokenize_enabled, scope, sources)}
            />
          }
          hint={`Inherits: ${inherited.tokenize_enabled ? "Yes" : "No"}`}
        >
          {(p) => (
            <Select
              {...p}
              disabled={readOnly || saveMut.isPending}
              value={draft.tokenize_enabled}
              onChange={(e) => setDraft((d) => ({ ...d, tokenize_enabled: e.target.value }))}
            >
              <option value={INHERIT}>
                {`Inherit (${inherited.tokenize_enabled ? "Yes" : "No"})`}
              </option>
              <option value="true">Yes — use upstream vLLM /tokenize</option>
              <option value="false">No — estimate locally</option>
            </Select>
          )}
        </Field>

        {NUMBER_FIELDS.map((def) => {
          const inheritedVal = inherited[def.key];
          return (
            <Field
              key={def.key}
              label={
                <LabelWithSource
                  label={def.label}
                  source={sourceBadge(def.key, draft[def.key], scope, sources)}
                />
              }
              hint={`Inherits: ${inheritedVal} (${def.min}–${def.max})`}
            >
              {(p) => (
                <Input
                  {...p}
                  type="number"
                  min={def.min}
                  max={def.max}
                  className="readout"
                  disabled={readOnly || saveMut.isPending}
                  placeholder={String(inheritedVal)}
                  value={draft[def.key]}
                  onChange={(e) => setDraft((d) => ({ ...d, [def.key]: e.target.value }))}
                />
              )}
            </Field>
          );
        })}

        <Field
          label={
            <LabelWithSource
              label="Summary helper model"
              source={sourceBadge("summary_model", draft.summary_model, scope, sources)}
            />
          }
          hint={`Inherits: ${inherited.summary_model || "extractive fallback"}`}
        >
          {(p) => (
            <Input
              {...p}
              disabled={readOnly || saveMut.isPending}
              placeholder={inherited.summary_model || "Extractive fallback if empty"}
              value={draft.summary_model}
              onChange={(e) => setDraft((d) => ({ ...d, summary_model: e.target.value }))}
            />
          )}
        </Field>

        <Field
          label={
            <LabelWithSource
              label="Embedding model"
              source={sourceBadge("embedding_model", draft.embedding_model, scope, sources)}
            />
          }
          hint={`Inherits: ${inherited.embedding_model || "none"}`}
        >
          {(p) => (
            <Input
              {...p}
              disabled={readOnly || saveMut.isPending}
              placeholder={inherited.embedding_model || "e.g. bge-m3"}
              value={draft.embedding_model}
              onChange={(e) => setDraft((d) => ({ ...d, embedding_model: e.target.value }))}
            />
          )}
        </Field>
      </div>

      {error && (
        <p role="alert" className="text-caption text-down">
          {error}
        </p>
      )}

      {!readOnly && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-4">
          <Button
            type="button"
            variant="ghost"
            disabled={(!hasSavedOverrides && !hasDraftOverrides) || saveMut.isPending}
            loading={saveMut.isPending && saveMut.variables === null}
            onClick={handleResetAll}
          >
            <RotateCcw className="size-3.5" aria-hidden />
            Reset all to inherit
          </Button>
          <Button
            type="submit"
            variant="primary"
            loading={saveMut.isPending && saveMut.variables !== null}
          >
            Save overrides
          </Button>
        </div>
      )}
    </form>
  );
}
