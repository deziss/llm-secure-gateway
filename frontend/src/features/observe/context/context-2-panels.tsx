import { useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  Bot,
  Layers,
  Pencil,
  Plus,
  RefreshCw,
  RotateCcw,
  Trash2,
  UserCog,
} from "lucide-react";
import { type FormEvent, useEffect, useId, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { useApiMutation } from "@/lib/mutation";
import {
  agentProfilesQuery,
  type ContextAgentProfile,
  type ContextConfigSource,
  type ContextEffectivePolicyResponse,
  type ContextLayerName,
  type ContextLayerState,
  type ContextMode,
  type ContextOverrideConfig,
  type ContextOverrideKey,
  contextOverridesQuery,
  createAgentProfile,
  deleteAgentProfile,
  effectiveContextPolicyQuery,
  updateAgentProfile,
  updateUserContextConfig,
  userContextConfigQuery,
} from "./api";
import { CONTEXT_NON_GLOBAL_MODE_LABELS } from "./context-override-form";

const INHERIT = "__inherit__";

const LAYER_ORDER: readonly ContextLayerName[] = ["global", "project", "api_key", "user", "agent"];

const LAYER_LABELS: Record<ContextLayerName, string> = {
  global: "Global",
  project: "Project",
  api_key: "API key",
  user: "User",
  agent: "Agent",
};

const FIELD_DEFS: readonly { key: ContextOverrideKey; label: string }[] = [
  { key: "mode", label: "Mode" },
  { key: "isolate_agents", label: "Isolate agents" },
  { key: "tokenize_enabled", label: "Use upstream /tokenize" },
  { key: "bg_summary_pct", label: "Background summary threshold (%)" },
  { key: "compact_trigger_pct", label: "Compaction trigger (%)" },
  { key: "target_pct", label: "Target utilization (%)" },
  { key: "keep_recent_turns", label: "Keep recent turns on compact" },
  { key: "keep_recent_tool_pairs", label: "Keep recent tool pairs" },
  { key: "blob_min_bytes", label: "Min tool output bytes to archive" },
  { key: "summary_model", label: "Summary helper model" },
  { key: "embedding_model", label: "Embedding model" },
];

export interface ProjectOptionRef {
  id: string;
  label: string;
}

export interface UserOptionRef {
  id: string;
  label: string;
}

function sourceTone(source: ContextConfigSource | undefined): "neutral" | "accent" | "ok" | "warn" {
  switch (source) {
    case "project":
      return "ok";
    case "api_key":
    case "key":
      return "accent";
    case "user":
    case "agent":
      return "warn";
    default:
      return "neutral";
  }
}

function normalizeSourceLabel(source: ContextConfigSource | undefined): string {
  if (!source) return "global";
  if (source === "key") return "api_key";
  if (source === "legacy_policy") return "legacy";
  return source;
}

function layerStateTone(state: ContextLayerState): "neutral" | "accent" | "ok" | "warn" | "down" {
  switch (state) {
    case "active":
      return "ok";
    case "partial":
      return "accent";
    case "off":
      return "down";
    default:
      return "neutral";
  }
}

function getLayerConfig(
  data: ContextEffectivePolicyResponse,
  layer: ContextLayerName,
): ContextOverrideConfig | null | undefined {
  if (layer === "global") return data.global as unknown as ContextOverrideConfig;
  if (layer === "api_key") return data.api_key ?? data.key ?? null;
  return data[layer] ?? null;
}

function hasEffectiveOverride(config: ContextOverrideConfig | null | undefined): boolean {
  if (!config) return false;
  return Object.entries(config).some(([k, v]) => {
    if (v === null || v === undefined || v === "") return false;
    if (k === "mode" && v === "off") return false;
    return true;
  });
}

function resolveLayerState(
  data: ContextEffectivePolicyResponse,
  layer: ContextLayerName,
): ContextLayerState {
  const raw =
    data.inheritance?.[layer] ?? (layer === "api_key" ? data.inheritance?.key : undefined);
  if (typeof raw === "string") return raw;
  if (raw && typeof raw === "object") {
    const candidate = raw.state ?? raw.status;
    if (candidate) return candidate;
  }
  if (layer === "global") {
    return data.effective.mode === "off" && data.global.mode === "off" ? "off" : "active";
  }
  const cfg = getLayerConfig(data, layer);
  if (!cfg || !hasEffectiveOverride(cfg)) return "inherit";
  const allFieldsSet = FIELD_DEFS.filter(
    (f) => f.key !== "embedding_model" && f.key !== "summary_model",
  ).every((f) => {
    const v = cfg[f.key];
    return v !== null && v !== undefined && v !== "" && !(f.key === "mode" && v === "off");
  });
  return allFieldsSet ? "active" : "partial";
}

function formatFieldValue(key: ContextOverrideKey, value: unknown): string {
  if (value === null || value === undefined || value === "") {
    if (key === "summary_model") return "extractive fallback";
    if (key === "embedding_model") return "none";
    return "—";
  }
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return String(value);
}

function summarizeConfig(config: ContextOverrideConfig | null | undefined): string[] {
  if (!config) return [];
  return Object.entries(config)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => (k === "mode" && v === "off" ? "mode: off (inherit)" : `${k}: ${String(v)}`));
}

interface CompactProfileDraft {
  mode: string;
  compact_trigger_pct: string;
  target_pct: string;
  keep_recent_turns: string;
  summary_model: string;
  isolate_agents: string;
}

function emptyCompactDraft(): CompactProfileDraft {
  return {
    mode: INHERIT,
    compact_trigger_pct: "",
    target_pct: "",
    keep_recent_turns: "",
    summary_model: "",
    isolate_agents: INHERIT,
  };
}

function draftFromConfig(config: ContextOverrideConfig | null | undefined): CompactProfileDraft {
  const next = emptyCompactDraft();
  if (!config) return next;
  if (config.mode !== null && config.mode !== undefined && config.mode !== "") {
    next.mode = String(config.mode);
  }
  if (config.compact_trigger_pct != null && config.compact_trigger_pct !== "") {
    next.compact_trigger_pct = String(config.compact_trigger_pct);
  }
  if (config.target_pct != null && config.target_pct !== "") {
    next.target_pct = String(config.target_pct);
  }
  if (config.keep_recent_turns != null && config.keep_recent_turns !== "") {
    next.keep_recent_turns = String(config.keep_recent_turns);
  }
  if (config.summary_model != null && config.summary_model !== "") {
    next.summary_model = String(config.summary_model);
  }
  if (
    config.isolate_agents !== null &&
    config.isolate_agents !== undefined &&
    config.isolate_agents !== ""
  ) {
    next.isolate_agents =
      config.isolate_agents === true || config.isolate_agents === "true" ? "true" : "false";
  }
  return next;
}

function validateAndBuildConfig(
  draft: CompactProfileDraft,
  includeIsolateAgents: boolean,
): { config: ContextOverrideConfig | null; error?: string } {
  const out: ContextOverrideConfig = {};
  if (draft.mode && draft.mode !== INHERIT) {
    out.mode = draft.mode as ContextMode;
  }
  const numericBounds: readonly {
    key: "compact_trigger_pct" | "target_pct" | "keep_recent_turns";
    label: string;
    min: number;
    max: number;
  }[] = [
    { key: "compact_trigger_pct", label: "Compaction trigger (%)", min: 30, max: 95 },
    { key: "target_pct", label: "Target utilization (%)", min: 10, max: 90 },
    { key: "keep_recent_turns", label: "Keep recent turns on compact", min: 2, max: 128 },
  ];
  for (const field of numericBounds) {
    const raw = draft[field.key].trim();
    if (!raw) continue;
    const n = Number(raw);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < field.min || n > field.max) {
      return {
        config: null,
        error: `${field.label} must be a whole number between ${field.min} and ${field.max}.`,
      };
    }
    out[field.key] = n;
  }
  const summaryModel = draft.summary_model.trim();
  if (summaryModel) out.summary_model = summaryModel;
  if (includeIsolateAgents && draft.isolate_agents && draft.isolate_agents !== INHERIT) {
    out.isolate_agents = draft.isolate_agents === "true";
  }
  return { config: Object.keys(out).length > 0 ? out : null };
}

export function InheritancePreviewPanel({
  projectOptions,
  userOptions = [],
}: {
  projectOptions: ProjectOptionRef[];
  userOptions?: UserOptionRef[];
}) {
  const [ownerId, setOwnerId] = useState("");
  const [keyPrefix, setKeyPrefix] = useState("");
  const [userId, setUserId] = useState("");
  const [agentId, setAgentId] = useState("");

  const keyListId = useId();
  const userListId = useId();
  const agentListId = useId();

  const overridesQ = useQuery(contextOverridesQuery);
  const agentsQ = useQuery(agentProfilesQuery(ownerId));
  const effectiveQ = useQuery(
    effectiveContextPolicyQuery({
      owner_id: ownerId,
      key_prefix: keyPrefix,
      user_id: userId,
      agent_id: agentId,
    }),
  );

  const keyOptions = useMemo(() => {
    const set = new Set<string>();
    for (const k of overridesQ.data?.keys ?? []) {
      if (!ownerId || k.owner_id === ownerId) set.add(k.prefix);
    }
    return [...set].sort();
  }, [overridesQ.data?.keys, ownerId]);

  const agentOptions = useMemo(() => {
    const set = new Set<string>();
    for (const a of agentsQ.data?.agents ?? []) {
      set.add(a.agent_name);
    }
    return [...set].sort();
  }, [agentsQ.data?.agents]);

  const data = effectiveQ.data;

  return (
    <Panel>
      <PanelHeader
        icon={<Layers aria-hidden />}
        title="Inheritance preview"
        description="Inspect the effective context policy resolved across global → project → API key → user → agent."
        actions={
          <Button size="sm" variant="secondary" onClick={() => void effectiveQ.refetch()}>
            <RefreshCw className="size-3.5" aria-hidden />
            Refresh
          </Button>
        }
      />
      <div className="space-y-4 p-4">
        <p className="text-caption text-ink-muted">
          Setting <span className="readout font-medium text-ink">mode=&quot;off&quot;</span> at
          non-global layers (<span className="font-medium text-ink">project</span>,{" "}
          <span className="font-medium text-ink">api_key</span>,{" "}
          <span className="font-medium text-ink">user</span>,{" "}
          <span className="font-medium text-ink">agent</span>) means{" "}
          <span className="font-medium text-ink">inherit</span> from lower layers; only global{" "}
          <span className="readout font-medium text-ink">off</span> disables context management.
        </p>

        <div className="grid gap-3 md:grid-cols-2 lg:grid-cols-4">
          <Field label="Project / owner">
            {(p) => (
              <Select {...p} value={ownerId} onChange={(e) => setOwnerId(e.target.value)}>
                <option value="">Global only</option>
                {projectOptions.map((opt) => (
                  <option key={opt.id} value={opt.id}>
                    {opt.label === opt.id ? opt.id : `${opt.label} (${opt.id})`}
                  </option>
                ))}
              </Select>
            )}
          </Field>

          <Field label="API key prefix">
            {(p) => (
              <>
                <Input
                  {...p}
                  list={keyListId}
                  placeholder="e.g. sk-gw-abc123"
                  className="readout"
                  value={keyPrefix}
                  onChange={(e) => setKeyPrefix(e.target.value)}
                />
                <datalist id={keyListId}>
                  {keyOptions.map((prefix) => (
                    <option key={prefix} value={prefix} />
                  ))}
                </datalist>
              </>
            )}
          </Field>

          <Field label="User ID">
            {(p) => (
              <>
                <Input
                  {...p}
                  list={userListId}
                  placeholder="e.g. usr_123"
                  className="readout"
                  value={userId}
                  onChange={(e) => setUserId(e.target.value)}
                />
                <datalist id={userListId}>
                  {userOptions.map((u) => (
                    <option key={u.id} value={u.id}>
                      {u.label}
                    </option>
                  ))}
                </datalist>
              </>
            )}
          </Field>

          <Field label="Agent name / ID">
            {(p) => (
              <>
                <Input
                  {...p}
                  list={agentListId}
                  placeholder="e.g. code-reviewer"
                  className="readout"
                  value={agentId}
                  onChange={(e) => setAgentId(e.target.value)}
                />
                <datalist id={agentListId}>
                  {agentOptions.map((name) => (
                    <option key={name} value={name} />
                  ))}
                </datalist>
              </>
            )}
          </Field>
        </div>

        {effectiveQ.isPending ? (
          <div className="space-y-3">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-44 w-full" />
          </div>
        ) : effectiveQ.isError || !data ? (
          <p role="alert" className="text-sm text-down">
            {effectiveQ.error instanceof Error
              ? effectiveQ.error.message
              : "Failed to load effective context policy."}
          </p>
        ) : (
          <>
            <ul
              aria-label="Layer inheritance states"
              className="flex flex-wrap items-center gap-2 rounded-control border border-hairline bg-inset px-3 py-2.5"
            >
              {LAYER_ORDER.map((layer, idx) => {
                const state = resolveLayerState(data, layer);
                return (
                  <li key={layer} className="inline-flex items-center gap-2">
                    {idx > 0 && <ArrowRight className="size-3.5 text-ink-faint" aria-hidden />}
                    <span
                      data-testid={`layer-state-${layer}`}
                      className="inline-flex items-center gap-1.5 text-caption font-medium text-ink"
                    >
                      <span>{LAYER_LABELS[layer]}</span>
                      <Badge tone={layerStateTone(state)}>{state}</Badge>
                    </span>
                  </li>
                );
              })}
            </ul>

            <div className="overflow-x-auto rounded-control border border-hairline">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-hairline bg-inset text-micro uppercase tracking-wider text-ink-muted">
                  <tr>
                    <th className="px-3 py-2 font-semibold">Field</th>
                    <th className="px-3 py-2 font-semibold">Effective value</th>
                    <th className="px-3 py-2 font-semibold">Source</th>
                    <th className="px-3 py-2 font-semibold">Layer overrides</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-hairline">
                  {FIELD_DEFS.map((field) => {
                    const source = data.sources?.[field.key];
                    const effectiveVal = data.effective?.[field.key];
                    const overrideChips = LAYER_ORDER.slice(1)
                      .map((layer) => {
                        const raw = getLayerConfig(data, layer)?.[field.key];
                        if (raw === null || raw === undefined || raw === "") return null;
                        return {
                          layer,
                          text:
                            field.key === "mode" && raw === "off"
                              ? `${layer}: off (inherit)`
                              : `${layer}: ${formatFieldValue(field.key, raw)}`,
                        };
                      })
                      .filter((x): x is { layer: ContextLayerName; text: string } => x !== null);

                    return (
                      <tr key={field.key} data-testid={`effective-row-${field.key}`}>
                        <td className="px-3 py-2 font-medium text-ink">{field.label}</td>
                        <td className="readout px-3 py-2 text-ink">
                          {formatFieldValue(field.key, effectiveVal)}
                        </td>
                        <td className="px-3 py-2">
                          <Badge tone={sourceTone(source)}>{normalizeSourceLabel(source)}</Badge>
                        </td>
                        <td className="px-3 py-2">
                          {overrideChips.length === 0 ? (
                            <span className="text-caption text-ink-faint">—</span>
                          ) : (
                            <div className="flex flex-wrap gap-1">
                              {overrideChips.map((chip) => (
                                <Badge key={chip.layer} tone="neutral" className="readout">
                                  {chip.text}
                                </Badge>
                              ))}
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>
    </Panel>
  );
}

export function UserContextOverridePanel({
  userOptions = [],
  isAdmin,
}: {
  userOptions?: UserOptionRef[];
  isAdmin: boolean;
}) {
  const [userInput, setUserInput] = useState("");
  const [activeUserId, setActiveUserId] = useState("");
  const [draft, setDraft] = useState<CompactProfileDraft>(emptyCompactDraft);
  const [error, setError] = useState<string>();
  const userListId = useId();

  const userQ = useQuery({
    ...userContextConfigQuery(activeUserId),
    enabled: activeUserId.trim().length > 0,
  });

  useEffect(() => {
    if (!userQ.data) return;
    setDraft(draftFromConfig(userQ.data.context_config));
    setError(undefined);
  }, [userQ.data]);

  const saveMut = useApiMutation(
    (vars: { userId: string; context_config: ContextOverrideConfig | null }) =>
      updateUserContextConfig(vars.userId, vars.context_config),
    {
      success: (_res, vars) =>
        vars.context_config === null
          ? `Reset context overrides for user ${vars.userId} to inherit.`
          : `Saved context overrides for user ${vars.userId}.`,
      invalidate: [
        ["context", "user-config", activeUserId.trim()],
        ["context", "effective"],
      ],
    },
  );

  function handleLoad(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const next = userInput.trim();
    setActiveUserId(next);
    if (!next) setDraft(emptyCompactDraft());
  }

  function handleSave() {
    if (!activeUserId.trim()) return;
    const { config, error: err } = validateAndBuildConfig(draft, false);
    if (err) {
      setError(err);
      return;
    }
    setError(undefined);
    saveMut.mutate({ userId: activeUserId.trim(), context_config: config });
  }

  function handleReset() {
    if (!activeUserId.trim()) return;
    setError(undefined);
    saveMut.mutate({ userId: activeUserId.trim(), context_config: null });
  }

  const savedConfig = userQ.data?.context_config ?? null;
  const savedKeys = summarizeConfig(savedConfig);
  const hasSaved = savedKeys.length > 0;

  return (
    <Panel>
      <PanelHeader
        icon={<UserCog aria-hidden />}
        title="User context override"
        description="Configure per-user context overrides that layer above global, project, and API key defaults."
      />
      <div className="space-y-4 p-4">
        <p className="text-caption text-ink-muted">
          Leaving a field blank or setting mode to{" "}
          <span className="readout font-medium text-ink">off</span> inherits from lower layers; only
          global <span className="readout font-medium text-ink">off</span> disables context
          management.
        </p>

        <form onSubmit={handleLoad} className="flex flex-wrap items-end gap-2">
          <div className="min-w-60 flex-1">
            <Field label="User ID">
              {(p) => (
                <>
                  <Input
                    {...p}
                    list={userListId}
                    placeholder="Enter user ID (e.g. usr_123)"
                    className="readout"
                    value={userInput}
                    onChange={(e) => setUserInput(e.target.value)}
                  />
                  <datalist id={userListId}>
                    {userOptions.map((u) => (
                      <option key={u.id} value={u.id}>
                        {u.label}
                      </option>
                    ))}
                  </datalist>
                </>
              )}
            </Field>
          </div>
          <Button type="submit" variant="secondary" disabled={!userInput.trim()}>
            Load user
          </Button>
        </form>

        {!activeUserId ? (
          <p className="text-caption text-ink-muted">
            Select or enter a user ID and click{" "}
            <span className="font-medium text-ink">Load user</span> to inspect or edit their context
            override.
          </p>
        ) : userQ.isPending ? (
          <Skeleton className="h-32 w-full" />
        ) : userQ.isError ? (
          <p role="alert" className="text-sm text-down">
            {userQ.error instanceof Error
              ? userQ.error.message
              : "Failed to load user context override."}
          </p>
        ) : (
          <div className="space-y-4 border-t border-hairline pt-4">
            <div className="flex flex-wrap items-center gap-2 text-caption">
              <span className="font-medium text-ink">User:</span>
              <span className="readout text-ink">{activeUserId}</span>
              <Badge tone={hasSaved ? "warn" : "neutral"}>
                {hasSaved ? "override active" : "inherit"}
              </Badge>
            </div>

            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
              <div className="md:col-span-2 lg:col-span-3">
                <Field label="User mode" hint='Blank or "off" inherits from lower layers.'>
                  {(p) => (
                    <Select
                      {...p}
                      disabled={!isAdmin || saveMut.isPending}
                      value={draft.mode}
                      onChange={(e) => setDraft((d) => ({ ...d, mode: e.target.value }))}
                    >
                      <option value={INHERIT}>Inherit (blank)</option>
                      {(Object.keys(CONTEXT_NON_GLOBAL_MODE_LABELS) as ContextMode[]).map((k) => (
                        <option key={k} value={k}>
                          {CONTEXT_NON_GLOBAL_MODE_LABELS[k]}
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
              </div>

              <Field label="Compaction trigger (%)" hint="30–95, blank inherits">
                {(p) => (
                  <Input
                    {...p}
                    type="number"
                    min={30}
                    max={95}
                    className="readout"
                    disabled={!isAdmin || saveMut.isPending}
                    placeholder="Inherit"
                    value={draft.compact_trigger_pct}
                    onChange={(e) =>
                      setDraft((d) => ({ ...d, compact_trigger_pct: e.target.value }))
                    }
                  />
                )}
              </Field>

              <Field label="Target utilization (%)" hint="10–90, blank inherits">
                {(p) => (
                  <Input
                    {...p}
                    type="number"
                    min={10}
                    max={90}
                    className="readout"
                    disabled={!isAdmin || saveMut.isPending}
                    placeholder="Inherit"
                    value={draft.target_pct}
                    onChange={(e) => setDraft((d) => ({ ...d, target_pct: e.target.value }))}
                  />
                )}
              </Field>

              <Field label="Keep recent turns on compact" hint="2–128, blank inherits">
                {(p) => (
                  <Input
                    {...p}
                    type="number"
                    min={2}
                    max={128}
                    className="readout"
                    disabled={!isAdmin || saveMut.isPending}
                    placeholder="Inherit"
                    value={draft.keep_recent_turns}
                    onChange={(e) => setDraft((d) => ({ ...d, keep_recent_turns: e.target.value }))}
                  />
                )}
              </Field>

              <Field
                label="Summary helper model"
                hint="Blank inherits from lower layers"
                className="md:col-span-2 lg:col-span-3"
              >
                {(p) => (
                  <Input
                    {...p}
                    disabled={!isAdmin || saveMut.isPending}
                    placeholder="Inherit"
                    value={draft.summary_model}
                    onChange={(e) => setDraft((d) => ({ ...d, summary_model: e.target.value }))}
                  />
                )}
              </Field>
            </div>

            {error && (
              <p role="alert" className="text-caption text-down">
                {error}
              </p>
            )}

            {isAdmin && (
              <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline pt-4">
                <Button
                  type="button"
                  variant="ghost"
                  disabled={!hasSaved || saveMut.isPending}
                  loading={saveMut.isPending && saveMut.variables?.context_config === null}
                  onClick={handleReset}
                >
                  <RotateCcw className="size-3.5" aria-hidden />
                  Reset to inherit
                </Button>
                <Button
                  type="button"
                  variant="primary"
                  loading={saveMut.isPending && saveMut.variables?.context_config !== null}
                  onClick={handleSave}
                >
                  Save user override
                </Button>
              </div>
            )}
          </div>
        )}
      </div>
    </Panel>
  );
}

export function AgentProfilesPanel({
  projectOptions,
  userOptions = [],
  isAdmin,
}: {
  projectOptions: ProjectOptionRef[];
  userOptions?: UserOptionRef[];
  isAdmin: boolean;
}) {
  const confirm = useConfirm();
  const [ownerFilter, setOwnerFilter] = useState("");
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<ContextAgentProfile | null>(null);

  const agentsQ = useQuery(agentProfilesQuery(ownerFilter));

  const deleteMut = useApiMutation((id: string) => deleteAgentProfile(id), {
    success: "Agent profile deleted",
    invalidate: [
      ["context", "agents"],
      ["context", "effective"],
    ],
  });

  const projectNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of projectOptions) {
      map.set(p.id, p.label);
    }
    return map;
  }, [projectOptions]);

  async function onDelete(profile: ContextAgentProfile) {
    const ok = await confirm({
      title: `Delete agent profile ${profile.agent_name}?`,
      body: "Requests for this agent will revert to inheriting from user, API key, project, and global context settings.",
      confirmLabel: "Delete profile",
      danger: true,
    });
    if (ok) deleteMut.mutate(profile.id);
  }

  const rows = agentsQ.data?.agents ?? [];

  const cols: Column<ContextAgentProfile>[] = [
    {
      id: "agent_name",
      header: "Agent",
      sortValue: (r) => r.agent_name,
      cell: (r) => (
        <div className="min-w-0">
          <p className="readout truncate font-semibold text-ink">{r.agent_name}</p>
          {r.user_id && (
            <p className="readout truncate text-caption text-ink-muted">user: {r.user_id}</p>
          )}
        </div>
      ),
    },
    {
      id: "owner_id",
      header: "Project",
      sortValue: (r) => r.project_name || projectNameById.get(r.owner_id) || r.owner_id,
      cell: (r) => {
        const name = r.project_name ?? projectNameById.get(r.owner_id);
        return (
          <div className="min-w-0">
            <p className="truncate font-medium text-ink">{name || r.owner_id}</p>
            {name && name !== r.owner_id && (
              <p className="readout truncate text-caption text-ink-muted">{r.owner_id}</p>
            )}
          </div>
        );
      },
    },
    {
      id: "is_active",
      header: "Status",
      sortValue: (r) => (r.is_active ? 1 : 0),
      cell: (r) => (
        <Badge tone={r.is_active ? "ok" : "neutral"}>{r.is_active ? "active" : "inactive"}</Badge>
      ),
    },
    {
      id: "config",
      header: "Overrides",
      cell: (r) => {
        const parts = summarizeConfig(r.context_config);
        if (parts.length === 0) {
          return <Badge tone="neutral">inherit</Badge>;
        }
        return (
          <div className="flex flex-wrap gap-1">
            {parts.map((part) => (
              <Badge key={part} tone="neutral" className="readout">
                {part}
              </Badge>
            ))}
          </div>
        );
      },
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (r) =>
        isAdmin ? (
          <div className="flex items-center justify-end gap-1.5">
            <Button
              size="sm"
              variant="ghost"
              aria-label={`Edit ${r.agent_name}`}
              onClick={() => {
                setEditing(r);
                setDialogOpen(true);
              }}
            >
              <Pencil className="size-3.5" aria-hidden />
              Edit
            </Button>
            <Button
              size="sm"
              variant="ghost"
              aria-label={`Delete ${r.agent_name}`}
              className="text-ink-muted hover:bg-down-soft hover:text-down"
              loading={deleteMut.isPending && deleteMut.variables === r.id}
              onClick={() => void onDelete(r)}
            >
              <Trash2 className="size-3.5" aria-hidden />
              Delete
            </Button>
          </div>
        ) : (
          <span className="text-caption text-ink-faint">Read-only</span>
        ),
    },
  ];

  const filterControl = (
    <Select
      aria-label="Filter agent profiles by project"
      className="h-8 w-auto min-w-44 text-xs"
      value={ownerFilter}
      onChange={(e) => setOwnerFilter(e.target.value)}
    >
      <option value="">All projects</option>
      {projectOptions.map((opt) => (
        <option key={opt.id} value={opt.id}>
          {opt.label === opt.id ? opt.id : `${opt.label} (${opt.id})`}
        </option>
      ))}
    </Select>
  );

  return (
    <Panel>
      <PanelHeader
        icon={<Bot aria-hidden />}
        title="Agent profiles"
        description='Manage per-agent context overrides. Setting mode to "off" or leaving fields blank inherits from lower layers.'
        actions={
          <div className="flex items-center gap-2">
            <Button size="sm" variant="secondary" onClick={() => void agentsQ.refetch()}>
              <RefreshCw className="size-3.5" aria-hidden />
              Refresh
            </Button>
            {isAdmin && (
              <Button
                size="sm"
                variant="primary"
                onClick={() => {
                  setEditing(null);
                  setDialogOpen(true);
                }}
              >
                <Plus className="size-3.5" aria-hidden />
                New agent profile
              </Button>
            )}
          </div>
        }
      />

      {agentsQ.isError ? (
        <p role="alert" className="p-4 text-sm text-down">
          {agentsQ.error instanceof Error
            ? agentsQ.error.message
            : "Failed to load agent profiles."}
        </p>
      ) : !agentsQ.isPending && rows.length === 0 ? (
        <>
          {(projectOptions.length > 0 || ownerFilter !== "") && (
            <div className="flex flex-wrap items-center justify-end gap-2 border-b border-hairline px-3 py-2.5">
              {filterControl}
            </div>
          )}
          <EmptyState title="No agent profiles yet">
            Create an agent profile to override compaction or memory behavior for specific agents.
            Leaving fields blank or setting mode to &quot;off&quot; inherits from lower layers.
          </EmptyState>
        </>
      ) : (
        <DataTable<ContextAgentProfile>
          compact
          pageSize={25}
          caption="Agent context profiles"
          rows={rows}
          loading={agentsQ.isPending}
          columns={cols}
          rowKey={(r) => r.id}
          searchText={(r) =>
            `${r.agent_name} ${r.owner_id} ${r.project_name ?? ""} ${r.user_id ?? ""}`
          }
          searchLabel="Filter agent profiles"
          toolbar={filterControl}
        />
      )}

      <AgentProfileDialog
        open={dialogOpen}
        profile={editing}
        defaultOwnerId={ownerFilter || projectOptions[0]?.id || ""}
        projectOptions={projectOptions}
        userOptions={userOptions}
        onClose={() => {
          setDialogOpen(false);
          setEditing(null);
        }}
      />
    </Panel>
  );
}

function AgentProfileDialog({
  open,
  profile,
  defaultOwnerId,
  projectOptions,
  userOptions,
  onClose,
}: {
  open: boolean;
  profile: ContextAgentProfile | null;
  defaultOwnerId: string;
  projectOptions: ProjectOptionRef[];
  userOptions: UserOptionRef[];
  onClose: () => void;
}) {
  const isEdit = profile !== null;
  const userListId = useId();
  const [ownerId, setOwnerId] = useState(defaultOwnerId);
  const [agentName, setAgentName] = useState("");
  const [userId, setUserId] = useState("");
  const [isActive, setIsActive] = useState(true);
  const [draft, setDraft] = useState<CompactProfileDraft>(emptyCompactDraft);
  const [error, setError] = useState<string>();

  useEffect(() => {
    if (!open) return;
    if (profile) {
      setOwnerId(profile.owner_id);
      setAgentName(profile.agent_name);
      setUserId(profile.user_id ?? "");
      setIsActive(profile.is_active);
      setDraft(draftFromConfig(profile.context_config));
    } else {
      setOwnerId(defaultOwnerId);
      setAgentName("");
      setUserId("");
      setIsActive(true);
      setDraft(emptyCompactDraft());
    }
    setError(undefined);
  }, [open, profile, defaultOwnerId]);

  const createMut = useApiMutation(
    (body: {
      owner_id: string;
      user_id?: string | null;
      agent_name: string;
      context_config: ContextOverrideConfig;
      is_active: boolean;
    }) => createAgentProfile(body),
    {
      success: (_res, vars) => `Created agent profile ${vars.agent_name}`,
      invalidate: [
        ["context", "agents"],
        ["context", "effective"],
      ],
      onSuccess: onClose,
    },
  );

  const updateMut = useApiMutation(
    (vars: {
      id: string;
      body: {
        user_id?: string | null;
        agent_name: string;
        context_config: ContextOverrideConfig | null;
        is_active: boolean;
      };
    }) => updateAgentProfile(vars.id, vars.body),
    {
      success: (_res, vars) => `Updated agent profile ${vars.body.agent_name}`,
      invalidate: [
        ["context", "agents"],
        ["context", "effective"],
      ],
      onSuccess: onClose,
    },
  );

  const isPending = createMut.isPending || updateMut.isPending;

  function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const trimmedOwner = ownerId.trim();
    const trimmedAgent = agentName.trim();
    if (!trimmedOwner) {
      setError("Project / owner ID is required.");
      return;
    }
    if (!trimmedAgent) {
      setError("Agent name is required.");
      return;
    }
    const { config, error: cfgErr } = validateAndBuildConfig(draft, true);
    if (cfgErr) {
      setError(cfgErr);
      return;
    }
    setError(undefined);
    const trimmedUser = userId.trim();
    if (isEdit && profile) {
      updateMut.mutate({
        id: profile.id,
        body: {
          agent_name: trimmedAgent,
          user_id: trimmedUser || null,
          context_config: config,
          is_active: isActive,
        },
      });
    } else {
      createMut.mutate({
        owner_id: trimmedOwner,
        user_id: trimmedUser || undefined,
        agent_name: trimmedAgent,
        context_config: config ?? {},
        is_active: isActive,
      });
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={isEdit ? `Edit agent profile ${profile.agent_name}` : "New agent profile"}
      description='Setting mode to "off" or leaving fields blank inherits from lower layers; only global "off" disables context management.'
      size="lg"
      footer={
        <>
          <Button type="button" onClick={onClose} disabled={isPending}>
            Cancel
          </Button>
          <Button type="submit" form="agent-profile-form" variant="primary" loading={isPending}>
            {isEdit ? "Save changes" : "Create profile"}
          </Button>
        </>
      }
    >
      <form id="agent-profile-form" onSubmit={handleSubmit} className="space-y-4">
        <div className="grid gap-4 md:grid-cols-2">
          <Field label="Project / owner ID">
            {(p) =>
              projectOptions.length > 0 && !isEdit ? (
                <Select
                  {...p}
                  disabled={isPending}
                  value={ownerId}
                  onChange={(e) => setOwnerId(e.target.value)}
                >
                  {projectOptions.map((opt) => (
                    <option key={opt.id} value={opt.id}>
                      {opt.label === opt.id ? opt.id : `${opt.label} (${opt.id})`}
                    </option>
                  ))}
                </Select>
              ) : (
                <Input
                  {...p}
                  disabled={isEdit || isPending}
                  className="readout"
                  placeholder="e.g. proj_default"
                  value={ownerId}
                  onChange={(e) => setOwnerId(e.target.value)}
                />
              )
            }
          </Field>

          <Field label="Agent name">
            {(p) => (
              <Input
                {...p}
                disabled={isPending}
                className="readout"
                placeholder="e.g. code-reviewer"
                value={agentName}
                onChange={(e) => setAgentName(e.target.value)}
              />
            )}
          </Field>

          <Field
            label="User ID (optional)"
            hint="Leave blank to apply to all users in the project."
          >
            {(p) => (
              <>
                <Input
                  {...p}
                  list={userListId}
                  disabled={isPending}
                  className="readout"
                  placeholder="All users"
                  value={userId}
                  onChange={(e) => setUserId(e.target.value)}
                />
                <datalist id={userListId}>
                  {userOptions.map((u) => (
                    <option key={u.id} value={u.id}>
                      {u.label}
                    </option>
                  ))}
                </datalist>
              </>
            )}
          </Field>

          <div className="flex items-center pt-5">
            <Switch
              checked={isActive}
              onCheckedChange={setIsActive}
              disabled={isPending}
              label="Active"
              description="Inactive profiles are ignored during policy resolution."
            />
          </div>
        </div>

        <div className="grid gap-4 border-t border-hairline pt-4 md:grid-cols-2 lg:grid-cols-3">
          <div className="md:col-span-2 lg:col-span-3">
            <Field
              label="Mode"
              hint='Blank or "off" inherits from lower layers (user → API key → project → global).'
            >
              {(p) => (
                <Select
                  {...p}
                  disabled={isPending}
                  value={draft.mode}
                  onChange={(e) => setDraft((d) => ({ ...d, mode: e.target.value }))}
                >
                  <option value={INHERIT}>Inherit (blank)</option>
                  {(Object.keys(CONTEXT_NON_GLOBAL_MODE_LABELS) as ContextMode[]).map((k) => (
                    <option key={k} value={k}>
                      {CONTEXT_NON_GLOBAL_MODE_LABELS[k]}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          </div>

          <Field label="Compaction trigger (%)" hint="30–95, blank inherits">
            {(p) => (
              <Input
                {...p}
                type="number"
                min={30}
                max={95}
                className="readout"
                disabled={isPending}
                placeholder="Inherit"
                value={draft.compact_trigger_pct}
                onChange={(e) => setDraft((d) => ({ ...d, compact_trigger_pct: e.target.value }))}
              />
            )}
          </Field>

          <Field label="Target utilization (%)" hint="10–90, blank inherits">
            {(p) => (
              <Input
                {...p}
                type="number"
                min={10}
                max={90}
                className="readout"
                disabled={isPending}
                placeholder="Inherit"
                value={draft.target_pct}
                onChange={(e) => setDraft((d) => ({ ...d, target_pct: e.target.value }))}
              />
            )}
          </Field>

          <Field label="Keep recent turns on compact" hint="2–128, blank inherits">
            {(p) => (
              <Input
                {...p}
                type="number"
                min={2}
                max={128}
                className="readout"
                disabled={isPending}
                placeholder="Inherit"
                value={draft.keep_recent_turns}
                onChange={(e) => setDraft((d) => ({ ...d, keep_recent_turns: e.target.value }))}
              />
            )}
          </Field>

          <Field label="Summary helper model" hint="Blank inherits">
            {(p) => (
              <Input
                {...p}
                disabled={isPending}
                placeholder="Inherit"
                value={draft.summary_model}
                onChange={(e) => setDraft((d) => ({ ...d, summary_model: e.target.value }))}
              />
            )}
          </Field>

          <Field label="Isolate agents" hint="Separate context per agent">
            {(p) => (
              <Select
                {...p}
                disabled={isPending}
                value={draft.isolate_agents}
                onChange={(e) => setDraft((d) => ({ ...d, isolate_agents: e.target.value }))}
              >
                <option value={INHERIT}>Inherit (blank)</option>
                <option value="true">Yes — separate context per agent</option>
                <option value="false">No — share context across agents</option>
              </Select>
            )}
          </Field>
        </div>

        {error && (
          <p role="alert" className="text-caption text-down">
            {error}
          </p>
        )}
      </form>
    </Dialog>
  );
}
