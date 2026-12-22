import { useQuery } from "@tanstack/react-query";
import { ShieldAlert, ShieldCheck } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/field";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { useApiMutation } from "@/lib/mutation";
import { type SystemSetting, settingsKeys } from "./api";
import type { SettingValues } from "./controls";
import { parseBool } from "./logic";

export interface GuardrailPack {
  id: string;
  name: string;
  version: string;
  category: string;
  severity: string;
  phases: string[];
  description: string;
  references: string[];
  rule_count: number;
  rule_ids: string[];
}

interface GuardrailPacksResponse {
  packs: GuardrailPack[];
  enabled: string[];
}

export const guardrailPacksKeys = {
  all: ["settings", "guardrail-packs"] as const,
};

function SeverityBadge({ severity }: { severity: string }) {
  const key = severity.trim().toLowerCase();
  const tone =
    key === "critical"
      ? "bg-down-soft text-down"
      : key === "high"
        ? "bg-warn-soft text-warn"
        : "bg-inset text-ink-muted";
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-micro font-semibold uppercase tracking-wide",
        tone,
      )}
    >
      <span
        aria-hidden
        className={cn(
          "size-1.5 bg-current",
          key === "critical"
            ? "rounded-none"
            : key === "high"
              ? "rotate-45 rounded-none"
              : "rounded-full",
        )}
      />
      {severity}
    </span>
  );
}

function sameIdSet(a: Set<string>, b: Set<string>): boolean {
  if (a.size !== b.size) return false;
  for (const id of a) {
    if (!b.has(id)) return false;
  }
  return true;
}

/** Opt-in bundled guardrail packs stored as a comma-separated list in GUARDRAIL_PACKS. */
export function GuardrailPacksPanel({ values }: { values: SettingValues }) {
  const query = useQuery({
    queryKey: guardrailPacksKeys.all,
    queryFn: () => api<GuardrailPacksResponse>("/admin/settings/guardrail-packs"),
  });

  const packs = query.data?.packs ?? [];
  const serverEnabled = useMemo(() => new Set(query.data?.enabled ?? []), [query.data?.enabled]);
  const [draft, setDraft] = useState<Set<string>>(() => new Set());

  useEffect(() => {
    if (query.data) {
      setDraft(new Set(query.data.enabled));
    }
  }, [query.data]);

  const save = useApiMutation(
    (value: string) =>
      api<SystemSetting>("/admin/settings/GUARDRAIL_PACKS", {
        method: "PATCH",
        body: { value },
      }),
    {
      invalidate: [settingsKeys.settings, guardrailPacksKeys.all],
      success: (_res, value) => {
        const count = value ? value.split(",").filter(Boolean).length : 0;
        return count > 0
          ? `Saved ${count} guardrail ${count === 1 ? "pack" : "packs"}`
          : "All guardrail packs disabled";
      },
    },
  );

  const dirty = useMemo(
    () => query.data !== undefined && !sameIdSet(draft, serverEnabled),
    [draft, query.data, serverEnabled],
  );

  const guardrailsOn = parseBool(values.get("ENABLE_GUARDRAILS"));
  const allEnabled = packs.length > 0 && packs.every((p) => draft.has(p.id));
  const noneEnabled = draft.size === 0;

  const togglePack = (id: string, enabled: boolean) => {
    setDraft((prev) => {
      const next = new Set(prev);
      if (enabled) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const handleSave = () => {
    const ordered = packs.filter((p) => draft.has(p.id)).map((p) => p.id);
    save.mutate(ordered.join(","));
  };

  return (
    <Panel>
      <PanelHeader
        icon={<ShieldCheck aria-hidden />}
        title="Bundled guardrail packs"
        description="Opt-in, zero-dependency detection rule packs evaluated against prompts, responses, and tool traffic."
        actions={
          <>
            <Button
              size="sm"
              variant="secondary"
              disabled={query.isLoading || query.isError || allEnabled || save.isPending}
              onClick={() => setDraft(new Set(packs.map((p) => p.id)))}
            >
              Enable all
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={query.isLoading || query.isError || noneEnabled || save.isPending}
              onClick={() => setDraft(new Set())}
            >
              Disable all
            </Button>
            <Button
              size="sm"
              variant="primary"
              disabled={!dirty || query.isLoading || query.isError}
              loading={save.isPending}
              onClick={handleSave}
            >
              Save
            </Button>
          </>
        }
      />

      <div className="grid gap-4 p-4">
        {!guardrailsOn && (
          <div className="flex items-start gap-2 rounded-control bg-warn-soft px-3 py-2 text-caption text-warn">
            <ShieldAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            <p>
              <code className="font-mono font-semibold">ENABLE_GUARDRAILS</code> is currently off.
              You can configure packs now, and they will apply globally once guardrails are enabled
              (or on projects that override guardrails on).
            </p>
          </div>
        )}

        {query.isLoading ? (
          <div className="grid gap-3 sm:grid-cols-2">
            {Array.from({ length: 6 }, (_, i) => `pack-skeleton-${i}`).map((key) => (
              <div
                key={key}
                className="grid gap-3 rounded-control border border-hairline bg-inset/40 p-3.5"
              >
                <div className="flex items-center justify-between gap-3">
                  <Skeleton className="h-4 w-44" />
                  <Skeleton className="h-6 w-10 rounded-full" />
                </div>
                <div className="flex gap-2">
                  <Skeleton className="h-4 w-16 rounded-full" />
                  <Skeleton className="h-4 w-24" />
                </div>
                <Skeleton className="h-8 w-full" />
                <div className="flex gap-1.5">
                  <Skeleton className="h-5 w-16" />
                  <Skeleton className="h-5 w-16" />
                </div>
              </div>
            ))}
          </div>
        ) : query.isError ? (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-3 rounded-control bg-down-soft px-3 py-2.5 text-sm text-down"
          >
            <span>
              {query.error instanceof Error
                ? query.error.message
                : "Could not load guardrail packs."}
            </span>
            <Button size="sm" variant="secondary" onClick={() => query.refetch()}>
              Retry
            </Button>
          </div>
        ) : packs.length === 0 ? (
          <p className="text-caption text-ink-faint">No bundled guardrail packs are available.</p>
        ) : (
          <>
            <div className="flex items-center justify-between gap-2 text-caption text-ink-muted">
              <span className="readout">
                {draft.size} of {packs.length} {packs.length === 1 ? "pack" : "packs"} enabled
              </span>
              {dirty && <span className="text-warn">Unsaved changes</span>}
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              {packs.map((pack) => {
                const checked = draft.has(pack.id);
                return (
                  <div
                    key={pack.id}
                    className={cn(
                      "grid content-start gap-2.5 rounded-control border p-3.5 transition-colors",
                      checked
                        ? "border-accent/40 bg-accent-soft/20"
                        : "border-hairline bg-inset/40",
                    )}
                  >
                    <Switch
                      checked={checked}
                      disabled={save.isPending}
                      label={pack.name}
                      onCheckedChange={(on) => togglePack(pack.id, on)}
                    />

                    <div className="flex flex-wrap items-center gap-2 text-caption text-ink-faint">
                      <SeverityBadge severity={pack.severity} />
                      <span className="font-mono text-micro text-ink-muted">{pack.category}</span>
                      <span aria-hidden>·</span>
                      <span className="font-mono text-micro">v{pack.version}</span>
                      <span aria-hidden>·</span>
                      <span className="readout text-micro text-ink-muted">
                        {pack.rule_count} {pack.rule_count === 1 ? "rule" : "rules"}
                      </span>
                    </div>

                    <p className="text-caption text-ink-muted">{pack.description}</p>

                    <div className="flex flex-wrap gap-1.5 pt-0.5">
                      {pack.phases.map((phase) => (
                        <span
                          key={phase}
                          className="rounded-control border border-hairline bg-raised px-1.5 py-0.5 font-mono text-micro text-ink-muted"
                        >
                          {phase}
                        </span>
                      ))}
                    </div>
                  </div>
                );
              })}
            </div>
          </>
        )}
      </div>
    </Panel>
  );
}
