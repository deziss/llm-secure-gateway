import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { RefreshCw, Search, SlidersHorizontal, Trash2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Page, PageHeader, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Tabs } from "@/components/ui/tabs";
import { ownersQuery } from "@/features/projects/api";
import { ContextConfigDialog } from "@/features/projects/context-config-dialog";
import { atLeast, hasCap, useUIContext } from "@/features/session/api";
import { usersQuery } from "@/features/users/api";
import { fmtAge, fmtNumber } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import {
  type ContextConfig,
  type ContextEventRow,
  type ContextMode,
  type ContextOverrideConfig,
  type ContextRetrieveResponse,
  type ContextSessionRow,
  contextMetricsQuery,
  contextOverridesQuery,
  contextSessionDetailQuery,
  contextSessionsQuery,
  deleteContextSession,
  retrieveSessionContext,
  updateContextSettings,
  updateKeyContextConfig,
  updateProjectContextConfig,
} from "./api";
import {
  AgentProfilesPanel,
  InheritancePreviewPanel,
  UserContextOverridePanel,
  type UserOptionRef,
} from "./context-2-panels";
import { CONTEXT_MODE_LABELS } from "./context-override-form";

const route = getRouteApi("/_admin/observe/context");

const CONTEXT_TABS = [
  { value: "sessions", label: "Sessions" },
  { value: "settings", label: "Settings" },
] as const;

export type ContextTabValue = (typeof CONTEXT_TABS)[number]["value"];

const fmtPct = (v: number | null | undefined) =>
  v == null || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(1)}%`;

type SelectedSession = {
  session_id: string;
  owner_id: string;
  project_name?: string | null;
  api_key_prefix?: string | null;
};

type OverrideEditTarget =
  | { kind: "project"; owner: { id: string; name: string } }
  | { kind: "key"; apiKey: { prefix: string; owner_id: string; project_name?: string | null } };

interface ProjectOption {
  id: string;
  label: string;
}

export function ContextPage() {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();

  const [selectedOwner, setSelectedOwner] = useState("");
  const [seenProjects, setSeenProjects] = useState<Map<string, string>>(new Map());
  const metricsQ = useQuery(contextMetricsQuery);
  const sessionsQ = useQuery(contextSessionsQuery(selectedOwner));
  const ownersQ = useQuery({ ...ownersQuery, enabled: hasCap(ctx, "projects") });
  const usersQ = useQuery({ ...usersQuery, enabled: hasCap(ctx, "users") });
  const [selected, setSelected] = useState<SelectedSession | null>(null);

  const setTab = useCallback(
    (next: ContextTabValue) =>
      void navigate({ search: (s) => ({ ...s, tab: next }), replace: true }),
    [navigate],
  );

  const m = metricsQ.data?.metrics;
  const mode = metricsQ.data?.mode ?? "off";
  const sessions = sessionsQ.data?.sessions ?? [];

  useEffect(() => {
    if (sessions.length === 0) return;
    setSeenProjects((prev) => {
      let changed = false;
      const next = new Map(prev);
      for (const s of sessions) {
        const label = s.project_name || "";
        if (!next.has(s.owner_id) || (label && !next.get(s.owner_id))) {
          next.set(s.owner_id, label);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [sessions]);

  const projectOptions = useMemo<ProjectOption[]>(() => {
    const map = new Map<string, string>();
    for (const o of ownersQ.data ?? []) {
      map.set(o.id, o.name);
    }
    for (const [id, name] of seenProjects) {
      if (!map.has(id)) {
        map.set(id, name ? name : `${id} (deleted)`);
      }
    }
    if (selectedOwner && !map.has(selectedOwner)) {
      map.set(selectedOwner, selectedOwner);
    }
    return [...map.entries()]
      .map(([id, label]) => ({ id, label }))
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [ownersQ.data, seenProjects, selectedOwner]);

  const userOptions = useMemo<UserOptionRef[]>(
    () =>
      (usersQ.data ?? [])
        .map((u) => ({ id: u.id, label: u.email || u.id }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [usersQ.data],
  );

  const projectFilterControl = (
    <Select
      aria-label="Filter by project"
      className="h-8 w-auto min-w-44 text-xs"
      value={selectedOwner}
      onChange={(e) => setSelectedOwner(e.target.value)}
    >
      <option value="">All projects</option>
      {projectOptions.map((p) => (
        <option key={p.id} value={p.id}>
          {p.label === p.id ? p.id : `${p.label} (${p.id})`}
        </option>
      ))}
    </Select>
  );

  const cols: Column<ContextSessionRow>[] = [
    {
      id: "session_id",
      header: "Session",
      sortValue: (r) => r.session_id,
      cell: (r) => (
        <div className="min-w-0">
          <p className="readout truncate font-semibold text-ink">{r.session_id}</p>
          {r.active_task && <p className="truncate text-caption text-ink-muted">{r.active_task}</p>}
        </div>
      ),
    },
    {
      id: "owner_id",
      header: "Project",
      sortValue: (r) => r.project_name || r.owner_id,
      cell: (r) => (
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            {r.project_name ? (
              <span className="truncate font-semibold text-ink">{r.project_name}</span>
            ) : (
              <span className="readout truncate font-semibold text-ink">
                {r.owner_id} <span className="font-normal text-ink-faint">(deleted)</span>
              </span>
            )}
            {r.api_key_prefix && (
              <Badge tone="neutral" className="readout">
                {r.api_key_prefix}
              </Badge>
            )}
          </div>
          <p className="readout truncate text-caption text-ink-muted">{r.owner_id}</p>
        </div>
      ),
    },
    {
      id: "model",
      header: "Model",
      sortValue: (r) => r.model,
      cell: (r) => <span className="readout text-caption">{r.model || "—"}</span>,
    },
    {
      id: "tokens",
      header: "Tokens",
      align: "right",
      sortValue: (r) => r.current_tokens,
      cell: (r) => (
        <span className="readout whitespace-nowrap">
          {fmtNumber(r.current_tokens)}
          {r.max_context_tokens ? (
            <span className="text-ink-faint"> / {fmtNumber(r.max_context_tokens)}</span>
          ) : null}
        </span>
      ),
    },
    {
      id: "epoch",
      header: "Epoch",
      align: "right",
      sortValue: (r) => r.epoch,
      cell: (r) => <span className="readout">{r.epoch}</span>,
    },
    {
      id: "compactions",
      header: "Compactions",
      align: "right",
      sortValue: (r) => r.compaction_count,
      cell: (r) => <span className="readout">{r.compaction_count}</span>,
    },
    {
      id: "saved",
      header: "Saved tok",
      align: "right",
      sortValue: (r) => r.tokens_saved_total,
      cell: (r) => <span className="readout">{fmtNumber(r.tokens_saved_total)}</span>,
    },
    {
      id: "updated",
      header: "Updated",
      align: "right",
      sortValue: (r) => r.updated_at ?? "",
      cell: (r) => (
        <span className="text-caption text-ink-muted">
          {r.updated_at ? fmtAge(r.updated_at) : "—"}
        </span>
      ),
    },
  ];

  return (
    <Page>
      <PageHeader
        title="Context"
        description="Redis + Postgres session context management, reversible tool clearing, and APC-safe epoch compaction."
        actions={
          <div className="flex items-center gap-2">
            <Badge>{`mode: ${mode}`}</Badge>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => {
                void metricsQ.refetch();
                void sessionsQ.refetch();
              }}
            >
              <RefreshCw className="size-3.5" />
              Refresh
            </Button>
          </div>
        }
      />

      <dl className="grid grid-cols-2 gap-4 rounded-panel border border-hairline bg-raised p-4 md:grid-cols-5">
        <Stat label="Active mode" value={mode} />
        <Stat
          label="Observed requests"
          value={m ? fmtNumber(m.requests_observed) : "—"}
          sub={m ? `${m.forks_total} forks` : undefined}
        />
        <Stat label="Tokens saved" value={m ? fmtNumber(m.tokens_saved_total) : "—"} />
        <Stat
          label="Tool clears"
          value={m ? fmtNumber(m.tool_clears_total) : "—"}
          sub={m ? `${m.compactions_total} compactions` : undefined}
        />
        <Stat label="Avg APC cache hit" value={fmtPct(m?.avg_prefix_cache_hit_ratio)} />
      </dl>

      <Tabs value={tab} onValueChange={setTab} tabs={CONTEXT_TABS} label="Context sections" />

      {tab === "sessions" ? (
        <div className="space-y-4">
          <Panel>
            <PanelHeader
              title="Active context sessions"
              description="Click any session to inspect its epoch summary, event trail, or retrieve archived tool outputs."
            />
            {sessions.length === 0 ? (
              <>
                {(projectOptions.length > 0 || selectedOwner !== "") && (
                  <div className="flex flex-wrap items-center justify-end gap-2 border-b border-hairline px-3 py-2.5">
                    {projectFilterControl}
                  </div>
                )}
                <EmptyState title="No context sessions yet">
                  {selectedOwner
                    ? "No context sessions were found for the selected project."
                    : mode === "off"
                      ? "Switch mode from 'off' to 'observe', 'clear_tools', 'compact', or 'hybrid' in the Settings tab."
                      : "Sessions appear once requests pass through the proxy with context management enabled."}
                </EmptyState>
              </>
            ) : (
              <DataTable<ContextSessionRow>
                compact
                pageSize={25}
                caption="Context sessions"
                rows={sessions}
                columns={cols}
                rowKey={(r) => `${r.owner_id}:${r.session_id}`}
                searchText={(r) =>
                  `${r.project_name ?? ""} ${r.owner_id} ${r.api_key_prefix ?? ""} ${r.session_id} ${r.model} ${r.active_task ?? ""}`
                }
                searchLabel="Filter sessions"
                toolbar={projectFilterControl}
                onRowClick={(r) =>
                  setSelected({
                    session_id: r.session_id,
                    owner_id: r.owner_id,
                    project_name: r.project_name,
                    api_key_prefix: r.api_key_prefix,
                  })
                }
              />
            )}
          </Panel>

          {selected && (
            <SessionDetailPanel
              sessionId={selected.session_id}
              ownerId={selected.owner_id}
              initialProjectName={selected.project_name}
              initialApiKeyPrefix={selected.api_key_prefix}
              isAdmin={isAdmin}
              onClose={() => setSelected(null)}
            />
          )}
        </div>
      ) : (
        <div className="space-y-4">
          <SettingsPanel mode={mode} config={metricsQ.data?.config} isAdmin={isAdmin} />
          <InheritancePreviewPanel projectOptions={projectOptions} userOptions={userOptions} />
          <ActiveOverridesPanel />
          <UserContextOverridePanel userOptions={userOptions} isAdmin={isAdmin} />
          <AgentProfilesPanel
            projectOptions={projectOptions}
            userOptions={userOptions}
            isAdmin={isAdmin}
          />
        </div>
      )}
    </Page>
  );
}

function SessionDetailPanel({
  sessionId,
  ownerId,
  initialProjectName,
  initialApiKeyPrefix,
  isAdmin,
  onClose,
}: {
  sessionId: string;
  ownerId: string;
  initialProjectName?: string | null;
  initialApiKeyPrefix?: string | null;
  isAdmin: boolean;
  onClose: () => void;
}) {
  const detailQ = useQuery(contextSessionDetailQuery(sessionId, ownerId));
  const [queryText, setQueryText] = useState("");
  const [refId, setRefId] = useState("");
  const [retrieveResult, setRetrieveResult] = useState<ContextRetrieveResponse | null>(null);

  const retrieveMut = useApiMutation(
    (vars: { query?: string; ref_id?: string }) =>
      retrieveSessionContext(sessionId, { owner_id: ownerId, ...vars }),
    { onSuccess: (res) => setRetrieveResult(res) },
  );

  const deleteMut = useApiMutation(() => deleteContextSession(sessionId, ownerId), {
    success: "Context session deleted",
    invalidate: [
      ["context", "sessions"],
      ["context", "metrics"],
    ],
    onSuccess: onClose,
  });

  const s = detailQ.data?.session;
  const projectName = s?.project_name ?? initialProjectName ?? null;
  const apiKeyPrefix = s?.api_key_prefix ?? initialApiKeyPrefix ?? null;
  const events = detailQ.data?.events ?? [];

  const eventCols: Column<ContextEventRow>[] = [
    { id: "strategy", header: "Strategy", sortValue: (e) => e.strategy, cell: (e) => e.strategy },
    {
      id: "epoch",
      header: "Epoch",
      align: "right",
      sortValue: (e) => e.epoch,
      cell: (e) => <span className="readout">{e.epoch}</span>,
    },
    {
      id: "tokens",
      header: "Before → After",
      align: "right",
      sortValue: (e) => e.tokens_before - e.tokens_after,
      cell: (e) => (
        <span className="readout whitespace-nowrap">
          {fmtNumber(e.tokens_before)} → {fmtNumber(e.tokens_after)}
        </span>
      ),
    },
    {
      id: "items",
      header: "Items",
      align: "right",
      sortValue: (e) => e.items_affected,
      cell: (e) => <span className="readout">{e.items_affected}</span>,
    },
    {
      id: "dur",
      header: "Duration",
      align: "right",
      sortValue: (e) => e.duration_ms,
      cell: (e) => <span className="readout">{`${e.duration_ms.toFixed(1)} ms`}</span>,
    },
    {
      id: "detail",
      header: "Detail",
      sortValue: (e) => e.detail ?? "",
      cell: (e) => <span className="text-caption text-ink-muted">{e.detail ?? "—"}</span>,
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title={`Session ${sessionId}`}
        description={
          <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
            <span>
              Project:{" "}
              {projectName ? (
                <>
                  <span className="font-medium text-ink">{projectName}</span>{" "}
                  <span className="readout text-ink-muted">({ownerId})</span>
                </>
              ) : (
                <span className="readout text-ink-muted">{ownerId} (deleted)</span>
              )}
            </span>
            {apiKeyPrefix && (
              <span>
                · API key <span className="readout text-ink">{apiKeyPrefix}</span>
              </span>
            )}
            <span>· epoch {s?.epoch ?? "—"}</span>
            <span>· version {s?.memory_version ?? "—"}</span>
          </span>
        }
        actions={
          <div className="flex items-center gap-2">
            {isAdmin && (
              <Button
                size="sm"
                variant="danger"
                loading={deleteMut.isPending}
                onClick={() => deleteMut.mutate(undefined)}
              >
                <Trash2 className="size-3.5" />
                Delete
              </Button>
            )}
            <Button
              size="icon"
              variant="ghost"
              aria-label="Close session details"
              onClick={onClose}
            >
              <X className="size-4" />
            </Button>
          </div>
        }
      />

      <div className="space-y-4 p-4">
        {s?.summary_json && (
          <div className="rounded-control border border-hairline bg-inset p-3">
            <p className="mb-1 text-caption font-semibold text-ink">Latest epoch summary</p>
            <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words text-caption text-ink-muted">
              {JSON.stringify(s.summary_json, null, 2)}
            </pre>
          </div>
        )}

        <div className="flex flex-wrap items-end gap-2">
          <div className="min-w-56 flex-1">
            <Field label="Search archived memory">
              {(p) => (
                <Input
                  {...p}
                  placeholder="e.g. shared-lib.git or src/api/handler.py"
                  value={queryText}
                  onChange={(e) => setQueryText(e.target.value)}
                />
              )}
            </Field>
          </div>
          <div className="w-48">
            <Field label="Or exact ref_id">
              {(p) => (
                <Input
                  {...p}
                  placeholder="ctx_..."
                  value={refId}
                  onChange={(e) => setRefId(e.target.value)}
                />
              )}
            </Field>
          </div>
          <Button
            size="sm"
            loading={retrieveMut.isPending}
            onClick={() =>
              retrieveMut.mutate(
                refId.trim() ? { ref_id: refId.trim() } : { query: queryText.trim() },
              )
            }
          >
            <Search className="size-3.5" />
            Retrieve
          </Button>
        </div>

        {retrieveResult && (
          <div className="rounded-control border border-hairline bg-inset p-3">
            <p className="mb-1 text-caption font-semibold text-ink">
              {retrieveResult.mode === "ref"
                ? `Archived blob ${retrieveResult.blob?.ref_id ?? ""}`
                : `${retrieveResult.results?.length ?? 0} matching memories`}
            </p>
            {retrieveResult.mode === "ref" ? (
              <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words text-caption text-ink-muted">
                {retrieveResult.blob?.content || "(empty)"}
              </pre>
            ) : (
              <ul className="space-y-2 text-caption">
                {(retrieveResult.results ?? []).map((hit) => (
                  <li key={hit.ref_id} className="rounded border border-hairline bg-raised p-2">
                    <p className="font-semibold text-ink">
                      {hit.ref_id} · score {hit.score}
                      {hit.tool_name ? ` · ${hit.tool_name}` : ""}
                      {hit.repo_rev ? ` · rev ${hit.repo_rev}` : ""}
                    </p>
                    <p className="mt-1 whitespace-pre-wrap break-words text-ink-muted">
                      {hit.snippet}
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        <div>
          <p className="mb-2 text-caption font-semibold text-ink">Context events</p>
          {events.length === 0 ? (
            <p className="text-caption text-ink-muted">
              No compaction or clearing events recorded yet.
            </p>
          ) : (
            <DataTable<ContextEventRow>
              compact
              pageSize={15}
              caption="Context events"
              rows={events}
              columns={eventCols}
              rowKey={(e) => String(e.id)}
            />
          )}
        </div>
      </div>
    </Panel>
  );
}

function SettingsPanel({
  mode,
  config,
  isAdmin,
}: {
  mode: ContextMode;
  config?: ContextConfig;
  isAdmin: boolean;
}) {
  const [form, setForm] = useState<ContextConfig & { mode: ContextMode }>({
    mode,
    blob_min_bytes: config?.blob_min_bytes ?? 2048,
    keep_recent_tool_pairs: config?.keep_recent_tool_pairs ?? 4,
    keep_recent_turns: config?.keep_recent_turns ?? 8,
    bg_summary_pct: config?.bg_summary_pct ?? 55,
    compact_trigger_pct: config?.compact_trigger_pct ?? 65,
    target_pct: config?.target_pct ?? 45,
    summary_model: config?.summary_model ?? "",
    embedding_model: config?.embedding_model ?? "",
    tokenize_enabled: config?.tokenize_enabled ?? false,
  });

  useEffect(() => {
    if (!config) return;
    setForm({ mode, ...config });
  }, [mode, config]);

  const saveMut = useApiMutation(() => updateContextSettings(form), {
    success: "Context manager settings saved",
    invalidate: [
      ["context", "metrics"],
      ["context", "effective"],
    ],
  });

  return (
    <Panel>
      <PanelHeader
        title="Context manager settings"
        description={
          isAdmin
            ? "Global defaults stored in system settings. Per-project overrides can be set in policy profiles."
            : "Read-only view. Admins can update context management settings."
        }
      />
      <div className="grid gap-4 p-4 md:grid-cols-2 lg:grid-cols-3">
        <div className="md:col-span-2 lg:col-span-3">
          <Field label="Mode">
            {(p) => (
              <Select
                {...p}
                disabled={!isAdmin}
                value={form.mode}
                onChange={(e) => setForm((f) => ({ ...f, mode: e.target.value as ContextMode }))}
              >
                {(Object.keys(CONTEXT_MODE_LABELS) as ContextMode[]).map((k) => (
                  <option key={k} value={k}>
                    {CONTEXT_MODE_LABELS[k]}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>
        <Field label="Background summary threshold (%)">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={20}
              max={95}
              disabled={!isAdmin}
              value={form.bg_summary_pct}
              onChange={(e) => setForm((f) => ({ ...f, bg_summary_pct: Number(e.target.value) }))}
            />
          )}
        </Field>
        <Field label="Compaction trigger (%)">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={30}
              max={95}
              disabled={!isAdmin}
              value={form.compact_trigger_pct}
              onChange={(e) =>
                setForm((f) => ({ ...f, compact_trigger_pct: Number(e.target.value) }))
              }
            />
          )}
        </Field>
        <Field label="Target utilization (%)">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={10}
              max={90}
              disabled={!isAdmin}
              value={form.target_pct}
              onChange={(e) => setForm((f) => ({ ...f, target_pct: Number(e.target.value) }))}
            />
          )}
        </Field>
        <Field label="Min tool output bytes to archive">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={256}
              max={1048576}
              disabled={!isAdmin}
              value={form.blob_min_bytes}
              onChange={(e) => setForm((f) => ({ ...f, blob_min_bytes: Number(e.target.value) }))}
            />
          )}
        </Field>
        <Field label="Keep recent tool pairs">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={1}
              max={64}
              disabled={!isAdmin}
              value={form.keep_recent_tool_pairs}
              onChange={(e) =>
                setForm((f) => ({ ...f, keep_recent_tool_pairs: Number(e.target.value) }))
              }
            />
          )}
        </Field>
        <Field label="Keep recent turns on compact">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={2}
              max={128}
              disabled={!isAdmin}
              value={form.keep_recent_turns}
              onChange={(e) =>
                setForm((f) => ({ ...f, keep_recent_turns: Number(e.target.value) }))
              }
            />
          )}
        </Field>
        <Field label="Summary helper model (optional)">
          {(p) => (
            <Input
              {...p}
              disabled={!isAdmin}
              placeholder="Extractive fallback if empty"
              value={form.summary_model}
              onChange={(e) => setForm((f) => ({ ...f, summary_model: e.target.value }))}
            />
          )}
        </Field>
        <Field label="Embedding model (optional)">
          {(p) => (
            <Input
              {...p}
              disabled={!isAdmin}
              placeholder="e.g. bge-m3"
              value={form.embedding_model}
              onChange={(e) => setForm((f) => ({ ...f, embedding_model: e.target.value }))}
            />
          )}
        </Field>
        <label className="flex items-center gap-2 self-end pb-2 text-sm text-ink">
          <input
            type="checkbox"
            disabled={!isAdmin}
            checked={form.tokenize_enabled}
            onChange={(e) => setForm((f) => ({ ...f, tokenize_enabled: e.target.checked }))}
          />
          Use upstream vLLM /tokenize
        </label>
      </div>
      {isAdmin && (
        <div className="flex justify-end border-t border-hairline px-4 py-3">
          <Button loading={saveMut.isPending} onClick={() => saveMut.mutate(undefined)}>
            Save settings
          </Button>
        </div>
      )}
    </Panel>
  );
}

interface OverrideRow {
  rowKey: string;
  scope: "project" | "key";
  owner_id: string;
  project_name: string | null;
  prefix: string | null;
  config: ContextOverrideConfig;
  updated_at: string | null;
}

function summarizeOverride(config: ContextOverrideConfig): string[] {
  return Object.entries(config)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k}: ${String(v)}`);
}

function ActiveOverridesPanel() {
  const confirm = useConfirm();
  const overridesQ = useQuery(contextOverridesQuery);
  const [editing, setEditing] = useState<OverrideEditTarget | null>(null);

  const clearMut = useApiMutation(
    (row: OverrideRow) =>
      row.scope === "project"
        ? updateProjectContextConfig(row.owner_id, null)
        : updateKeyContextConfig(row.prefix ?? "", null),
    {
      success: (_res, row) =>
        row.scope === "project"
          ? `Cleared context overrides for ${row.project_name || row.owner_id}.`
          : `Cleared context overrides for key ${row.prefix}.`,
      invalidate: [
        contextOverridesQuery.queryKey,
        ["context", "project-config"],
        ["context", "key-config"],
      ],
    },
  );

  const rows = useMemo<OverrideRow[]>(() => {
    const out: OverrideRow[] = [];
    for (const p of overridesQ.data?.projects ?? []) {
      out.push({
        rowKey: `project:${p.owner_id}`,
        scope: "project",
        owner_id: p.owner_id,
        project_name: p.project_name ?? null,
        prefix: null,
        config: p.config,
        updated_at: p.updated_at ?? null,
      });
    }
    for (const k of overridesQ.data?.keys ?? []) {
      out.push({
        rowKey: `key:${k.prefix}`,
        scope: "key",
        owner_id: k.owner_id,
        project_name: k.project_name ?? null,
        prefix: k.prefix,
        config: k.config,
        updated_at: k.updated_at ?? null,
      });
    }
    return out;
  }, [overridesQ.data]);

  async function onClear(row: OverrideRow) {
    const label =
      row.scope === "project"
        ? `project ${row.project_name || row.owner_id}`
        : `API key ${row.prefix}`;
    const ok = await confirm({
      title: `Clear context overrides for ${label}?`,
      body: "All context settings will revert to inheriting from the parent scope.",
      confirmLabel: "Clear overrides",
      danger: true,
    });
    if (ok) clearMut.mutate(row);
  }

  const cols: Column<OverrideRow>[] = [
    {
      id: "scope",
      header: "Scope",
      sortValue: (r) => r.scope,
      cell: (r) => <Badge tone={r.scope === "key" ? "accent" : "ok"}>{r.scope}</Badge>,
    },
    {
      id: "target",
      header: "Target",
      sortValue: (r) =>
        r.scope === "key" ? (r.prefix ?? r.owner_id) : r.project_name || r.owner_id,
      cell: (r) =>
        r.scope === "project" ? (
          <div className="min-w-0">
            <p className="truncate font-semibold text-ink">
              {r.project_name ? (
                r.project_name
              ) : (
                <span className="readout">
                  {r.owner_id} <span className="font-normal text-ink-faint">(deleted)</span>
                </span>
              )}
            </p>
            <p className="readout truncate text-caption text-ink-muted">{r.owner_id}</p>
          </div>
        ) : (
          <div className="min-w-0">
            <p className="readout truncate font-semibold text-ink">{r.prefix}</p>
            <p className="truncate text-caption text-ink-muted">
              {r.project_name ? `${r.project_name} · ` : ""}
              <span className="readout">{r.owner_id}</span>
            </p>
          </div>
        ),
    },
    {
      id: "overrides",
      header: "Overrides",
      cell: (r) => {
        const parts = summarizeOverride(r.config);
        return (
          <div className="flex flex-wrap gap-1">
            {parts.map((p) => (
              <Badge key={p} tone="neutral" className="readout">
                {p}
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
      cell: (r) => (
        <div className="flex items-center justify-end gap-1.5">
          <Button
            size="sm"
            variant="ghost"
            onClick={() =>
              setEditing(
                r.scope === "project"
                  ? {
                      kind: "project",
                      owner: { id: r.owner_id, name: r.project_name || r.owner_id },
                    }
                  : {
                      kind: "key",
                      apiKey: {
                        prefix: r.prefix ?? "",
                        owner_id: r.owner_id,
                        project_name: r.project_name,
                      },
                    },
              )
            }
          >
            <SlidersHorizontal className="size-3.5" aria-hidden />
            Edit
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="text-ink-muted hover:bg-down-soft hover:text-down"
            loading={clearMut.isPending && clearMut.variables?.rowKey === r.rowKey}
            onClick={() => void onClear(r)}
          >
            <Trash2 className="size-3.5" aria-hidden />
            Clear
          </Button>
        </div>
      ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Active overrides"
        description="Projects and API keys with custom context settings overriding the global defaults above."
        actions={
          <Button size="sm" variant="secondary" onClick={() => void overridesQ.refetch()}>
            <RefreshCw className="size-3.5" aria-hidden />
            Refresh
          </Button>
        }
      />
      {overridesQ.isError ? (
        <p role="alert" className="p-4 text-sm text-down">
          {overridesQ.error instanceof Error
            ? overridesQ.error.message
            : "Failed to load active context overrides."}
        </p>
      ) : !overridesQ.isPending && rows.length === 0 ? (
        <EmptyState title="No custom overrides">
          All projects and API keys currently inherit the global context settings. Configure
          overrides from Projects &amp; keys.
        </EmptyState>
      ) : (
        <DataTable<OverrideRow>
          compact
          pageSize={25}
          caption="Active context overrides"
          rows={rows}
          loading={overridesQ.isPending}
          columns={cols}
          rowKey={(r) => r.rowKey}
          searchText={(r) => `${r.scope} ${r.prefix ?? ""} ${r.project_name ?? ""} ${r.owner_id}`}
          searchLabel="Filter overrides"
        />
      )}

      <ContextConfigDialog
        owner={editing?.kind === "project" ? editing.owner : null}
        apiKey={editing?.kind === "key" ? editing.apiKey : null}
        onClose={() => setEditing(null)}
      />
    </Panel>
  );
}
