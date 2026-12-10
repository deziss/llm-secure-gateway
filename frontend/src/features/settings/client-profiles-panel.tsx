import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox, Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { Divider } from "./parts";

export interface ClientProfile {
  enabled: boolean;
  thinking: string;
  stream_usage: boolean;
  drop_params: string[];
  concise: boolean;
  max_output_tokens: number | null;
}

interface Catalog {
  clients: { id: string; label: string; recommended: ClientProfile }[];
  thinking_modes: string[];
  concise_instruction: string;
  profiles: Record<string, ClientProfile>;
}

interface ProjectProfiles {
  overrides: Record<string, ClientProfile>;
  global: Record<string, ClientProfile>;
  effective: Record<string, ClientProfile>;
}

const THINKING_LABEL: Record<string, string> = {
  passthrough: "Pass through",
  reasoning_field: "Move to reasoning field",
  strip: "Remove",
};

export const clientProfileKeys = {
  catalog: ["settings", "client-profiles"] as const,
  project: (id: string) => ["projects", id, "client-profiles"] as const,
};

const sameProfile = (a: ClientProfile, b: ClientProfile) => JSON.stringify(a) === JSON.stringify(b);

/**
 * Per-client-agent output shaping (Claude Code, Codex, Copilot, ...).
 * Global scope edits the gateway default; project scope stores overrides on one project.
 */
export function ClientProfilesPanel({ ownerId }: { ownerId?: string }) {
  const catalog = useQuery({
    queryKey: clientProfileKeys.catalog,
    queryFn: () => api<Catalog>("/admin/client-profiles"),
  });
  const project = useQuery({
    queryKey: clientProfileKeys.project(ownerId ?? ""),
    queryFn: () => api<ProjectProfiles>(`/admin/projects/${ownerId}/client-profiles`),
    enabled: !!ownerId,
  });

  const base = ownerId ? project.data?.effective : catalog.data?.profiles;
  const [draft, setDraft] = useState<Record<string, ClientProfile>>({});
  const [overridden, setOverridden] = useState<Set<string>>(new Set());
  const [open, setOpen] = useState<string | null>(null);

  useEffect(() => {
    if (base) setDraft(structuredClone(base));
    if (project.data) setOverridden(new Set(Object.keys(project.data.overrides)));
  }, [base, project.data]);

  const save = useApiMutation(
    (profiles: Record<string, ClientProfile>) =>
      api(ownerId ? `/admin/projects/${ownerId}/client-profiles` : "/admin/client-profiles", {
        method: "PUT",
        body: { profiles },
      }),
    {
      invalidate: ownerId
        ? [clientProfileKeys.project(ownerId), clientProfileKeys.catalog]
        : [clientProfileKeys.catalog],
      success: "Client profiles saved",
    },
  );

  const dirty = useMemo(() => {
    if (!base) return false;
    if (ownerId && project.data) {
      const before = new Set(Object.keys(project.data.overrides));
      if (before.size !== overridden.size || [...before].some((k) => !overridden.has(k)))
        return true;
    }
    return Object.entries(draft).some(([k, v]) => {
      const b = base[k];
      return b !== undefined && !sameProfile(v, b);
    });
  }, [draft, base, overridden, ownerId, project.data]);

  if (!catalog.data || !base) {
    return (
      <Panel>
        <PanelHeader title="Client agents" description="Loading…" />
      </Panel>
    );
  }

  const set = (id: string, patch: Partial<ClientProfile>) => {
    setDraft((d) => {
      const cur = d[id];
      return cur ? { ...d, [id]: { ...cur, ...patch } } : d;
    });
    if (ownerId) setOverridden((s) => new Set(s).add(id));
  };

  const submit = () => {
    if (ownerId) {
      const out: Record<string, ClientProfile> = {};
      for (const id of overridden) {
        const p = draft[id];
        if (p) out[id] = p;
      }
      save.mutate(out);
    } else {
      save.mutate(draft);
    }
  };

  return (
    <Panel>
      <PanelHeader
        title={ownerId ? "Client agents for this project" : "Client agents"}
        description={
          ownerId
            ? "Override the gateway's client-agent settings for this project's keys."
            : "Shape requests and answers for the coding agent that sent them. The gateway detects the client from its User-Agent, or from the x-llm-gateway-client header."
        }
      />
      <ul className="grid">
        {catalog.data.clients.map((c, i) => {
          const p = draft[c.id];
          if (!p) return null;
          const expanded = open === c.id;
          const isOverride = overridden.has(c.id);
          return (
            <li key={c.id} className="grid gap-4 px-4 py-3">
              {i > 0 && <Divider />}
              <div className="flex items-center justify-between gap-4">
                <div className="min-w-0 flex-1">
                  <Switch
                    checked={p.enabled}
                    label={c.label}
                    description={summary(p)}
                    onCheckedChange={(on) => set(c.id, { enabled: on })}
                  />
                </div>
                <Button
                  size="sm"
                  variant="ghost"
                  aria-expanded={expanded}
                  onClick={() => setOpen(expanded ? null : c.id)}
                >
                  {expanded ? "Close" : "Configure"}
                </Button>
              </div>
              {expanded && (
                <div className="grid gap-4 rounded-control border border-hairline bg-inset/40 p-4 sm:grid-cols-2">
                  <Field label="Reasoning output" hint="What happens to <think> blocks.">
                    {(f) => (
                      <Select
                        {...f}
                        value={p.thinking}
                        onChange={(e) => set(c.id, { thinking: e.target.value })}
                      >
                        {catalog.data.thinking_modes.map((m) => (
                          <option key={m} value={m}>
                            {THINKING_LABEL[m] ?? m}
                          </option>
                        ))}
                      </Select>
                    )}
                  </Field>
                  <Field label="Max output tokens" hint="Empty keeps the client's own limit.">
                    {(f) => (
                      <Input
                        {...f}
                        type="number"
                        min={1}
                        inputMode="numeric"
                        value={p.max_output_tokens ?? ""}
                        onChange={(e) =>
                          set(c.id, {
                            max_output_tokens: e.target.value
                              ? Math.max(1, Number(e.target.value))
                              : null,
                          })
                        }
                      />
                    )}
                  </Field>
                  <Field
                    label="Drop request parameters"
                    hint="Comma-separated, e.g. parallel_tool_calls, logprobs."
                    className="sm:col-span-2"
                  >
                    {(f) => (
                      <Input
                        {...f}
                        value={p.drop_params.join(", ")}
                        onChange={(e) =>
                          set(c.id, {
                            drop_params: e.target.value
                              .split(",")
                              .map((s) => s.trim())
                              .filter(Boolean),
                          })
                        }
                      />
                    )}
                  </Field>
                  <Checkbox
                    label="Report token usage on streams"
                    checked={p.stream_usage}
                    onChange={(e) => set(c.id, { stream_usage: e.target.checked })}
                  />
                  <Checkbox
                    label="Ask for concise answers"
                    title={catalog.data.concise_instruction}
                    checked={p.concise}
                    onChange={(e) => set(c.id, { concise: e.target.checked })}
                  />
                  <div className="flex flex-wrap gap-2 sm:col-span-2">
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => set(c.id, structuredClone(c.recommended))}
                    >
                      Use recommended
                    </Button>
                    {ownerId && isOverride && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setOverridden((s) => {
                            const n = new Set(s);
                            n.delete(c.id);
                            return n;
                          });
                          const g = project.data?.global[c.id];
                          if (g) setDraft((d) => ({ ...d, [c.id]: structuredClone(g) }));
                        }}
                      >
                        Use gateway setting
                      </Button>
                    )}
                  </div>
                </div>
              )}
            </li>
          );
        })}
      </ul>
      <div className="flex justify-end gap-2 border-t border-hairline p-4">
        <Button
          variant="ghost"
          disabled={!dirty || save.isPending}
          onClick={() => {
            setDraft(structuredClone(base));
            if (project.data) setOverridden(new Set(Object.keys(project.data.overrides)));
          }}
        >
          Discard changes
        </Button>
        <Button variant="primary" disabled={!dirty || save.isPending} onClick={submit}>
          {save.isPending ? "Saving…" : "Save client profiles"}
        </Button>
      </div>
    </Panel>
  );
}

function summary(p: ClientProfile): string {
  if (!p.enabled) return "Off: requests pass through unchanged.";
  const bits = [`reasoning: ${THINKING_LABEL[p.thinking]?.toLowerCase() ?? p.thinking}`];
  if (p.stream_usage) bits.push("stream usage");
  if (p.concise) bits.push("concise");
  if (p.max_output_tokens) bits.push(`max ${p.max_output_tokens} tokens`);
  if (p.drop_params.length) bits.push(`drops ${p.drop_params.length} param(s)`);
  return bits.join(" · ");
}
