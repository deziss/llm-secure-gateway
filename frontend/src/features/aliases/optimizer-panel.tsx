import { useQuery } from "@tanstack/react-query";
import { Play, Plus, RotateCcw, Save, Sparkles, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox, Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import type { ModelServer } from "@/features/servers/api";
import { atLeast, useUIContext } from "@/features/session/api";
import {
  type ModelMetadata,
  type OptimizerCandidate,
  type OptimizerPolicy,
  type OptimizerPreset,
  type OptimizerSimulateResponse,
  type OptimizerWeights,
  optimizerPolicyQuery,
  useSimulateOptimizer,
  useUpdateOptimizerPolicy,
} from "./api";

const PRESET_OPTIONS: { value: OptimizerPreset; label: string; hint: string }[] = [
  {
    value: "balanced",
    label: "Balanced",
    hint: "25% cost · 25% latency · 30% quality · 20% capacity",
  },
  {
    value: "cost_first",
    label: "Cost first",
    hint: "70% cost · 10% latency · 10% quality · 10% capacity",
  },
  {
    value: "latency_first",
    label: "Latency first",
    hint: "10% cost · 70% latency · 10% quality · 10% capacity",
  },
  {
    value: "quality_first",
    label: "Quality first",
    hint: "10% cost · 10% latency · 70% quality · 10% capacity",
  },
  { value: "custom", label: "Custom", hint: "Use the custom weight sliders below" },
];

const FALLBACK_PRESETS: Record<Exclude<OptimizerPreset, "custom">, OptimizerWeights> = {
  balanced: { w_cost: 0.25, w_latency: 0.25, w_quality: 0.3, w_capacity: 0.2 },
  cost_first: { w_cost: 0.7, w_latency: 0.1, w_quality: 0.1, w_capacity: 0.1 },
  latency_first: { w_cost: 0.1, w_latency: 0.7, w_quality: 0.1, w_capacity: 0.1 },
  quality_first: { w_cost: 0.1, w_latency: 0.1, w_quality: 0.7, w_capacity: 0.1 },
};

const WEIGHT_FIELDS: {
  key: keyof OptimizerWeights;
  label: string;
  barClass: string;
}[] = [
  { key: "w_cost", label: "Cost", barClass: "bg-ok" },
  { key: "w_latency", label: "Latency", barClass: "bg-info" },
  { key: "w_quality", label: "Quality", barClass: "bg-chart-1" },
  { key: "w_capacity", label: "Capacity", barClass: "bg-chart-4" },
];

const SAMPLE_TOOL_DEF = [
  {
    type: "function",
    function: {
      name: "lookup_context",
      description: "Sample tool used during routing simulation",
      parameters: { type: "object", properties: {} },
    },
  },
];

function fmtUsd(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n === 0) return "$0.00";
  return n < 0.01 ? `$${n.toFixed(6)}` : `$${n.toFixed(4)}`;
}

function fmtLatency(s: number | null | undefined): string {
  if (s == null || !Number.isFinite(s)) return "—";
  return `${Math.round(s * 1000)} ms`;
}

function normalizeWeights(w: OptimizerWeights): OptimizerWeights {
  const total = w.w_cost + w.w_latency + w.w_quality + w.w_capacity;
  if (total <= 0) return { w_cost: 0, w_latency: 0, w_quality: 0, w_capacity: 0 };
  return {
    w_cost: w.w_cost / total,
    w_latency: w.w_latency / total,
    w_quality: w.w_quality / total,
    w_capacity: w.w_capacity / total,
  };
}

function defaultMeta(): ModelMetadata {
  return {
    quality_tier: 3,
    max_context_tokens: null,
    supports_tools: true,
    supports_vision: true,
  };
}

function formStateFromPolicy(p: OptimizerPolicy) {
  return {
    enabled: p.enabled,
    preset: p.preset,
    weights: { ...p.effective_weights },
    modelMetadata: Object.fromEntries(
      Object.entries(p.model_metadata ?? {}).map(([k, v]) => [k, { ...v }]),
    ),
  };
}

export function OptimizerPanel({ servers }: { servers: ModelServer[] }) {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const policyQuery = useQuery(optimizerPolicyQuery);
  const updatePolicy = useUpdateOptimizerPolicy();
  const simulate = useSimulateOptimizer();

  // Policy form state
  const [enabled, setEnabled] = useState(true);
  const [preset, setPreset] = useState<OptimizerPreset>("balanced");
  const [weights, setWeights] = useState<OptimizerWeights>(FALLBACK_PRESETS.balanced);
  const [modelMetadata, setModelMetadata] = useState<Record<string, ModelMetadata>>({});
  const [dirty, setDirty] = useState(false);

  // Add model metadata control
  const [newModelChoice, setNewModelChoice] = useState("");
  const [customModelName, setCustomModelName] = useState("");

  // Simulator state
  const [prompt, setPrompt] = useState(
    "Summarize the trade-offs between PostgreSQL indexing strategies and write a migration plan.",
  );
  const [requiresTools, setRequiresTools] = useState(false);
  const [overrideMode, setOverrideMode] = useState<"policy" | OptimizerPreset>("policy");
  const [simResult, setSimResult] = useState<OptimizerSimulateResponse | null>(null);

  useEffect(() => {
    if (!policyQuery.data || dirty) return;
    const next = formStateFromPolicy(policyQuery.data);
    setEnabled(next.enabled);
    setPreset(next.preset);
    setWeights(next.weights);
    setModelMetadata(next.modelMetadata);
  }, [policyQuery.data, dirty]);

  const knownModels = useMemo(() => {
    const set = new Set<string>();
    for (const srv of servers) {
      for (const m of srv.models ?? []) {
        if (m && m !== "*") set.add(m);
      }
    }
    return [...set].sort((a, b) => a.localeCompare(b));
  }, [servers]);

  const unconfiguredModels = useMemo(
    () => knownModels.filter((m) => !(m in modelMetadata)),
    [knownModels, modelMetadata],
  );

  const presetsMap = policyQuery.data?.presets ?? FALLBACK_PRESETS;
  const weightSum = weights.w_cost + weights.w_latency + weights.w_quality + weights.w_capacity;
  const normWeights = normalizeWeights(weights);
  const weightError = weightSum <= 0 ? "At least one weight must be greater than 0." : undefined;

  const handlePresetChange = (nextPreset: OptimizerPreset) => {
    setPreset(nextPreset);
    if (nextPreset !== "custom") {
      const pw = presetsMap[nextPreset] ?? FALLBACK_PRESETS[nextPreset];
      if (pw) setWeights({ ...pw });
    }
    setDirty(true);
  };

  const handleWeightChange = (key: keyof OptimizerWeights, raw: number) => {
    const clamped = Number.isFinite(raw) ? Math.max(0, Math.min(10, raw)) : 0;
    setWeights((prev) => ({ ...prev, [key]: Math.round(clamped * 100) / 100 }));
    setPreset("custom");
    setDirty(true);
  };

  const handleAddModelMeta = () => {
    const target = (newModelChoice === "__custom__" ? customModelName : newModelChoice).trim();
    if (!target) return;
    if (target in modelMetadata) return;
    setModelMetadata((prev) => ({ ...prev, [target]: defaultMeta() }));
    setNewModelChoice("");
    setCustomModelName("");
    setDirty(true);
  };

  const handleMetaUpdate = (model: string, patch: Partial<ModelMetadata>) => {
    setModelMetadata((prev) => ({
      ...prev,
      [model]: { ...(prev[model] ?? defaultMeta()), ...patch },
    }));
    setDirty(true);
  };

  const handleRemoveMeta = (model: string) => {
    setModelMetadata((prev) => {
      const next = { ...prev };
      delete next[model];
      return next;
    });
    setDirty(true);
  };

  const handleReset = () => {
    if (!policyQuery.data) return;
    const next = formStateFromPolicy(policyQuery.data);
    setEnabled(next.enabled);
    setPreset(next.preset);
    setWeights(next.weights);
    setModelMetadata(next.modelMetadata);
    setDirty(false);
  };

  const handleSave = () => {
    if (weightSum <= 0) return;
    updatePolicy.mutate(
      {
        enabled,
        preset,
        ...(preset === "custom" ? { weights } : {}),
        model_metadata: modelMetadata,
      },
      {
        onSuccess: (saved) => {
          const next = formStateFromPolicy(saved);
          setEnabled(next.enabled);
          setPreset(next.preset);
          setWeights(next.weights);
          setModelMetadata(next.modelMetadata);
          setDirty(false);
        },
      },
    );
  };

  const handleSimulate = () => {
    const trimmedPrompt = prompt.trim() || "Hello";
    const presetToSend: OptimizerPreset | undefined =
      overrideMode === "policy" ? undefined : overrideMode;
    const weightsToSend: OptimizerWeights | undefined =
      overrideMode === "custom" ? weights : undefined;

    simulate.mutate(
      {
        model: "auto",
        messages: [{ role: "user", content: trimmedPrompt }],
        tools: requiresTools ? SAMPLE_TOOL_DEF : undefined,
        preset: presetToSend,
        weights: weightsToSend,
      },
      {
        onSuccess: (res) => setSimResult(res),
      },
    );
  };

  const metaEntries = Object.entries(modelMetadata).sort(([a], [b]) => a.localeCompare(b));

  return (
    <Panel>
      <PanelHeader
        icon={<Sparkles aria-hidden />}
        title="Intelligent Model Optimization (auto)"
        description="Configure multi-objective routing weights and capabilities for model='auto', and dry-run routing decisions."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {dirty && (
              <Button variant="ghost" size="sm" onClick={handleReset}>
                <RotateCcw aria-hidden />
                Reset
              </Button>
            )}
            <Button
              variant="primary"
              size="sm"
              disabled={!isAdmin || !dirty || weightSum <= 0}
              loading={updatePolicy.isPending}
              onClick={handleSave}
              title={!isAdmin ? "Admin role required to update optimizer policy" : undefined}
            >
              <Save aria-hidden />
              Save policy
            </Button>
          </div>
        }
      />

      {policyQuery.isError ? (
        <p className="p-4 text-sm text-ink">
          Couldn&apos;t load optimizer policy.{" "}
          {policyQuery.error instanceof Error ? policyQuery.error.message : ""}
        </p>
      ) : policyQuery.isPending ? (
        <div className="grid gap-3 p-4 lg:grid-cols-2">
          <Skeleton className="h-44" />
          <Skeleton className="h-44" />
        </div>
      ) : (
        <div className="grid gap-6 p-4 xl:grid-cols-12">
          {/* Left: Policy + Model metadata */}
          <div className="space-y-5 xl:col-span-7">
            <div className="rounded-control border border-hairline bg-inset/50 p-3.5">
              <Switch
                checked={enabled}
                disabled={!isAdmin}
                onCheckedChange={(v) => {
                  setEnabled(v);
                  setDirty(true);
                }}
                label="Enable Intelligent Model Optimization"
                description="When enabled, requests to auto / smart-route are scored by cost, latency, quality, and capacity."
              />
            </div>

            <div className="space-y-3">
              <Field
                label="Routing preset"
                hint={PRESET_OPTIONS.find((p) => p.value === preset)?.hint}
              >
                {(p) => (
                  <Select
                    {...p}
                    disabled={!isAdmin}
                    value={preset}
                    onChange={(e) => handlePresetChange(e.target.value as OptimizerPreset)}
                  >
                    {PRESET_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>

              <div className="space-y-2.5 rounded-control border border-hairline bg-inset/40 p-3.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-caption font-semibold text-ink">Objective weights</span>
                  <span className="readout text-micro text-ink-muted">
                    Normalized shares sum to 100%
                  </span>
                </div>

                <div className="grid gap-3 sm:grid-cols-2">
                  {WEIGHT_FIELDS.map(({ key, label, barClass }) => {
                    const raw = weights[key];
                    const sharePct = Math.round(normWeights[key] * 100);
                    return (
                      <div key={key} className="space-y-1">
                        <div className="flex items-center justify-between gap-2 text-caption">
                          <span className="inline-flex items-center gap-1.5 font-medium text-ink">
                            <span
                              className={`inline-block size-2 rounded-full ${barClass}`}
                              aria-hidden
                            />
                            {label}
                          </span>
                          <span className="readout text-ink-muted">{sharePct}%</span>
                        </div>
                        <div className="flex items-center gap-2">
                          <input
                            type="range"
                            aria-label={`${label} weight slider`}
                            min={0}
                            max={1}
                            step={0.05}
                            disabled={!isAdmin}
                            value={Math.min(1, raw)}
                            onChange={(e) => handleWeightChange(key, Number(e.target.value))}
                            className="h-2 flex-1 cursor-pointer accent-[var(--color-accent)] disabled:cursor-not-allowed disabled:opacity-50"
                          />
                          <Input
                            type="number"
                            aria-label={`${label} weight value`}
                            min={0}
                            max={10}
                            step={0.05}
                            disabled={!isAdmin}
                            value={raw}
                            onChange={(e) => handleWeightChange(key, Number(e.target.value))}
                            className="readout h-8 w-20 px-2 text-right text-xs"
                          />
                        </div>
                      </div>
                    );
                  })}
                </div>
                {weightError && (
                  <p role="alert" className="text-caption text-down">
                    {weightError}
                  </p>
                )}
              </div>
            </div>

            {/* Per-model metadata */}
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-ink">Per-model capabilities</h3>
                  <p className="text-caption text-ink-muted">
                    Override quality tier (1–5), context window, and tool/vision support.
                  </p>
                </div>
              </div>

              {isAdmin && (
                <div className="flex flex-wrap items-center gap-2">
                  <Select
                    aria-label="Select model to configure"
                    className="h-8 w-56 text-xs"
                    value={newModelChoice}
                    onChange={(e) => setNewModelChoice(e.target.value)}
                  >
                    <option value="">Choose model...</option>
                    {unconfiguredModels.map((m) => (
                      <option key={m} value={m}>
                        {m}
                      </option>
                    ))}
                    <option value="__custom__">Custom model name...</option>
                  </Select>
                  {newModelChoice === "__custom__" && (
                    <Input
                      aria-label="Custom model name"
                      placeholder="e.g. gpt-4o-mini"
                      value={customModelName}
                      onChange={(e) => setCustomModelName(e.target.value)}
                      className="h-8 w-48 text-xs"
                    />
                  )}
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={
                      !newModelChoice ||
                      (newModelChoice === "__custom__" && !customModelName.trim())
                    }
                    onClick={handleAddModelMeta}
                  >
                    <Plus aria-hidden />
                    Add model
                  </Button>
                </div>
              )}

              {metaEntries.length === 0 ? (
                <div className="rounded-control border border-hairline bg-inset/30 px-3 py-4 text-center text-caption text-ink-muted">
                  No per-model metadata overrides configured. Defaults (tier 3, tools &amp; vision
                  enabled) apply until added.
                </div>
              ) : (
                <div className="overflow-x-auto rounded-control border border-hairline">
                  <table className="w-full border-collapse text-left text-caption">
                    <thead className="border-b border-hairline bg-inset/60 text-ink-muted">
                      <tr>
                        <th className="px-3 py-2 font-medium">Model</th>
                        <th className="px-2 py-2 font-medium">Quality tier</th>
                        <th className="px-2 py-2 font-medium">Max context</th>
                        <th className="px-2 py-2 font-medium">Tools</th>
                        <th className="px-2 py-2 font-medium">Vision</th>
                        {isAdmin && <th className="px-2 py-2 text-right font-medium">Remove</th>}
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-hairline">
                      {metaEntries.map(([modelName, meta]) => (
                        <tr key={modelName} className="hover:bg-inset/30">
                          <td className="px-3 py-2">
                            <span className="readout font-semibold text-ink">{modelName}</span>
                          </td>
                          <td className="px-2 py-2">
                            <Select
                              aria-label={`Quality tier for ${modelName}`}
                              className="h-8 w-24 text-xs"
                              disabled={!isAdmin}
                              value={String(meta.quality_tier)}
                              onChange={(e) =>
                                handleMetaUpdate(modelName, {
                                  quality_tier: Number(e.target.value),
                                })
                              }
                            >
                              <option value="1">1 (Fast)</option>
                              <option value="2">2</option>
                              <option value="3">3 (Std)</option>
                              <option value="4">4</option>
                              <option value="5">5 (Max)</option>
                            </Select>
                          </td>
                          <td className="px-2 py-2">
                            <Input
                              type="number"
                              aria-label={`Max context tokens for ${modelName}`}
                              placeholder="Auto"
                              min={1}
                              step={1024}
                              disabled={!isAdmin}
                              value={meta.max_context_tokens ?? ""}
                              onChange={(e) => {
                                const raw = e.target.value.trim();
                                const parsed = raw ? Math.max(1, Math.floor(Number(raw))) : null;
                                handleMetaUpdate(modelName, {
                                  max_context_tokens: Number.isFinite(parsed) ? parsed : null,
                                });
                              }}
                              className="readout h-8 w-28 px-2 text-xs"
                            />
                          </td>
                          <td className="px-2 py-2">
                            <input
                              type="checkbox"
                              aria-label={`${modelName} supports tools`}
                              disabled={!isAdmin}
                              checked={meta.supports_tools}
                              onChange={(e) =>
                                handleMetaUpdate(modelName, { supports_tools: e.target.checked })
                              }
                              className="size-4 accent-[var(--color-accent)]"
                            />
                          </td>
                          <td className="px-2 py-2">
                            <input
                              type="checkbox"
                              aria-label={`${modelName} supports vision`}
                              disabled={!isAdmin}
                              checked={meta.supports_vision}
                              onChange={(e) =>
                                handleMetaUpdate(modelName, { supports_vision: e.target.checked })
                              }
                              className="size-4 accent-[var(--color-accent)]"
                            />
                          </td>
                          {isAdmin && (
                            <td className="px-2 py-2 text-right">
                              <Button
                                variant="ghost"
                                size="icon"
                                aria-label={`Remove ${modelName} metadata`}
                                onClick={() => handleRemoveMeta(modelName)}
                                className="size-8 text-ink-muted hover:text-down"
                              >
                                <Trash2 className="size-3.5" aria-hidden />
                              </Button>
                            </td>
                          )}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>

          {/* Right: Interactive Simulate Routing Card */}
          <div className="xl:col-span-5">
            <div className="space-y-4 rounded-control border border-hairline bg-inset/40 p-4">
              <div>
                <h3 className="text-sm font-semibold text-ink">Simulate routing</h3>
                <p className="text-caption text-ink-muted">
                  Dry-run candidate selection, scoring, and exclusions without calling an upstream
                  model.
                </p>
              </div>

              <Field label="Sample prompt">
                {(p) => (
                  <Textarea
                    {...p}
                    rows={3}
                    value={prompt}
                    onChange={(e) => setPrompt(e.target.value)}
                    placeholder="Enter a sample user prompt..."
                    className="min-h-20 bg-raised text-sm"
                  />
                )}
              </Field>

              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Override mode">
                  {(p) => (
                    <Select
                      {...p}
                      value={overrideMode}
                      onChange={(e) =>
                        setOverrideMode(e.target.value as "policy" | OptimizerPreset)
                      }
                    >
                      <option value="policy">Use saved policy</option>
                      <option value="balanced">Preset: Balanced</option>
                      <option value="cost_first">Preset: Cost first</option>
                      <option value="latency_first">Preset: Latency first</option>
                      <option value="quality_first">Preset: Quality first</option>
                      <option value="custom">Current custom weights</option>
                    </Select>
                  )}
                </Field>

                <div className="flex items-end pb-1">
                  <Checkbox
                    label="Requires tools"
                    checked={requiresTools}
                    onChange={(e) => setRequiresTools(e.target.checked)}
                  />
                </div>
              </div>

              <div className="flex items-center justify-end">
                <Button
                  variant="primary"
                  size="sm"
                  loading={simulate.isPending}
                  onClick={handleSimulate}
                >
                  <Play aria-hidden />
                  Simulate
                </Button>
              </div>

              {simResult ? (
                <SimulationResultView result={simResult} />
              ) : (
                <EmptyState title="No simulation yet">
                  Click Simulate to preview which model &amp; backend would be selected.
                </EmptyState>
              )}
            </div>
          </div>
        </div>
      )}
    </Panel>
  );
}

function SimulationResultView({ result }: { result: OptimizerSimulateResponse }) {
  const { selected, candidates, excluded } = result;

  return (
    <div className="space-y-3 border-t border-hairline pt-3">
      {selected ? (
        <div className="space-y-2.5 rounded-control border border-ok/35 bg-ok-soft/40 p-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <div className="text-micro uppercase tracking-wider text-ink-muted">
                Selected target
              </div>
              <div className="readout text-sm font-bold text-ink">
                {selected.model} <span className="font-normal text-ink-muted">@</span>{" "}
                {selected.backend}
              </div>
            </div>
            <Badge tone="ok" className="readout">
              score {selected.total_score.toFixed(4)}
            </Badge>
          </div>

          <div className="flex flex-wrap gap-x-3 gap-y-1 text-caption text-ink-muted">
            <span>
              Complexity: <strong className="text-ink">{result.complexity_tier}</strong>
            </span>
            <span>
              Tokens:{" "}
              <strong className="readout text-ink">~{result.estimated_prompt_tokens}</strong>
            </span>
            <span>
              Est. cost:{" "}
              <strong className="readout text-ink">{fmtUsd(selected.estimated_cost_usd)}</strong>
            </span>
          </div>

          {/* 4-dimension score breakdown */}
          <div className="grid grid-cols-2 gap-2 pt-1">
            {(
              [
                { key: "cost", label: "Cost", bar: "bg-ok" },
                { key: "latency", label: "Latency", bar: "bg-info" },
                { key: "quality", label: "Quality", bar: "bg-chart-1" },
                { key: "capacity", label: "Capacity", bar: "bg-chart-4" },
              ] as const
            ).map(({ key, label, bar }) => {
              const val = selected.scores[key] ?? 0;
              return (
                <div key={key} className="space-y-1">
                  <div className="flex items-center justify-between text-micro">
                    <span className="text-ink-muted">{label}</span>
                    <span className="readout font-semibold text-ink">{val.toFixed(3)}</span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-cell">
                    <div
                      className={`h-full ${bar}`}
                      style={{ width: `${Math.max(0, Math.min(100, val * 100))}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <div className="rounded-control border border-down/35 bg-down-soft/50 p-3 text-caption text-down">
          <div className="font-semibold">No eligible candidate selected</div>
          <div className="readout mt-0.5">{result.reason}</div>
        </div>
      )}

      {/* Ranked surviving candidates */}
      {candidates.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-caption font-semibold text-ink">
            Ranked candidates ({candidates.length})
          </div>
          <div className="divide-y divide-hairline rounded-control border border-hairline bg-raised">
            {candidates.map((c: OptimizerCandidate, idx: number) => (
              <div key={`${c.backend}/${c.model}`} className="space-y-1 px-2.5 py-2 text-caption">
                <div className="flex items-center justify-between gap-2">
                  <span className="readout truncate font-semibold text-ink">
                    {idx + 1}. {c.model} <span className="font-normal text-ink-muted">@</span>{" "}
                    {c.backend}
                  </span>
                  <span className="readout shrink-0 font-semibold text-ink">
                    {c.total_score.toFixed(4)}
                  </span>
                </div>
                <div className="flex flex-wrap gap-x-3 gap-y-0.5 text-micro text-ink-muted">
                  <span className="readout">cost {c.scores.cost.toFixed(2)}</span>
                  <span className="readout">lat {c.scores.latency.toFixed(2)}</span>
                  <span className="readout">qual {c.scores.quality.toFixed(2)}</span>
                  <span className="readout">cap {c.scores.capacity.toFixed(2)}</span>
                  <span className="readout">{fmtUsd(c.estimated_cost_usd)}</span>
                  <span className="readout">{fmtLatency(c.avg_latency_s)}</span>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Excluded candidates */}
      {excluded.length > 0 && (
        <div className="space-y-1.5">
          <div className="text-caption font-semibold text-ink">
            Excluded candidates ({excluded.length})
          </div>
          <div className="divide-y divide-hairline rounded-control border border-hairline bg-raised">
            {excluded.map((e: OptimizerCandidate) => (
              <div
                key={`${e.backend}/${e.model}`}
                className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-caption"
              >
                <span className="readout text-ink">
                  {e.model} <span className="text-ink-muted">@</span> {e.backend}
                </span>
                <Badge tone="down" className="readout">
                  {e.exclusion_reason ?? "excluded"}
                </Badge>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
