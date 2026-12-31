import { useQuery } from "@tanstack/react-query";
import { Ban, Code2, Gauge, Layers, RotateCw } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";

type ScopeOption = UIContext["scope_options"][number];

import { atLeast, type UIContext, useUIContext } from "@/features/session/api";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import {
  type ApiKey,
  type IssuedKey,
  issueKey,
  keyExpiryDaysQuery,
  type Owner,
  ownerKeysQuery,
  ownersQuery,
  revokeKey,
  rotateKey,
  updateKey,
} from "./api";
import { ContextConfigDialog } from "./context-config-dialog";
import { activeKeys, keyLimitSummary, limitError, limitToText, parseLimit } from "./projects-logic";

/** Keys for one project: list, issue, rotate, revoke. The one-time key goes to onIssued. */
export function KeysDialog({
  owner,
  onClose,
  onIssued,
  onConnect,
}: {
  owner: Owner | null;
  onClose: () => void;
  onIssued: (k: IssuedKey) => void;
  onConnect: () => void;
}) {
  return (
    <Dialog
      open={owner !== null}
      onOpenChange={(o) => !o && onClose()}
      title={owner ? `API keys · ${owner.name}` : "API keys"}
      description={owner ? <span className="readout">{owner.id}</span> : undefined}
      size="xl"
    >
      {owner && <KeysBody owner={owner} onIssued={onIssued} onConnect={onConnect} />}
    </Dialog>
  );
}

function KeysBody({
  owner,
  onIssued,
  onConnect,
}: {
  owner: Owner;
  onIssued: (k: IssuedKey) => void;
  onConnect: () => void;
}) {
  const ctx = useUIContext();
  const confirm = useConfirm();
  const canEditLimits = atLeast(ctx, "manager");
  const [limitsFor, setLimitsFor] = useState<ApiKey | null>(null);
  const [contextFor, setContextFor] = useState<ApiKey | null>(null);
  const keys = useQuery(ownerKeysQuery(owner.id));
  const live = activeKeys(keys.data ?? []);
  const expiryDays = useQuery(keyExpiryDaysQuery).data ?? 0;
  const refresh = [ownerKeysQuery(owner.id).queryKey, ownersQuery.queryKey];

  const revoke = useApiMutation((prefix: string) => revokeKey(prefix), {
    success: (_r, prefix) => `Revoked key ${prefix}.`,
    invalidate: refresh,
  });

  const rotate = useApiMutation((prefix: string) => rotateKey(prefix), {
    success: "Key rotated. Copy the new key now; it is shown once.",
    invalidate: refresh,
    onSuccess: (res) => onIssued(res),
  });

  async function onRevoke(k: ApiKey) {
    const ok = await confirm({
      title: `Revoke key ${k.prefix}?`,
      body: "Clients using this key stop working immediately. This cannot be undone.",
      confirmLabel: "Revoke key",
      danger: true,
    });
    if (ok) revoke.mutate(k.prefix);
  }

  async function onRotate(k: ApiKey) {
    const ok = await confirm({
      title: `Rotate key ${k.prefix}?`,
      body: `A replacement key with the same owner and scopes is issued. The old key keeps working for ${k.rotation_grace_days} day${k.rotation_grace_days === 1 ? "" : "s"}, then stops.`,
      confirmLabel: "Rotate key",
    });
    if (ok) rotate.mutate(k.prefix);
  }

  return (
    <div className="grid gap-6 lg:grid-cols-[1fr_20rem]">
      <section aria-labelledby="active-keys-title" className="min-w-0">
        <h3 id="active-keys-title" className="sign mb-2 text-ink-muted">
          Active keys · <span className="readout">{live.length}</span> of{" "}
          <span className="readout">{owner.max_keys}</span> allowed
        </h3>
        {keys.isPending ? (
          <Skeleton className="h-16" />
        ) : live.length === 0 ? (
          <EmptyState title="No active keys">
            Issue a key to let a client call the gateway as this project.
          </EmptyState>
        ) : (
          <ul className="divide-y divide-hairline rounded-control border border-hairline">
            {live.map((k) => (
              <li key={k.prefix} className="grid gap-2 p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="readout font-semibold">
                    {k.prefix}
                    <span className="text-ink-faint">••••••••</span>
                  </span>
                  <RowActions
                    actions={[
                      {
                        icon: Code2,
                        label: `Connect snippets for ${k.prefix}`,
                        onClick: () => onConnect(),
                      },
                      {
                        icon: RotateCw,
                        label: `Rotate ${k.prefix}`,
                        tone: "accent",
                        loading: rotate.isPending && rotate.variables === k.prefix,
                        onClick: () => void onRotate(k),
                      },
                      ...(canEditLimits
                        ? [
                            {
                              icon: Gauge,
                              label: `Limits for ${k.prefix}`,
                              onClick: () => setLimitsFor(k),
                            },
                            {
                              icon: Layers,
                              label: `Context settings for ${k.prefix}`,
                              onClick: () => setContextFor(k),
                            },
                          ]
                        : []),
                      {
                        icon: Ban,
                        label: `Revoke ${k.prefix}`,
                        tone: "danger",
                        onClick: () => void onRevoke(k),
                      },
                    ]}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-1.5 text-caption text-ink-muted">
                  {k.scopes.map((s) => (
                    <Badge key={s} tone="accent" className="readout">
                      {s}
                    </Badge>
                  ))}
                  <span>
                    Created {fmtAge(k.created_at)} · Expires{" "}
                    {k.expires_at ? fmtAge(k.expires_at) : "Never"}
                  </span>
                  {k.rotated_from && <span>Replaces {k.rotated_from}</span>}
                  {k.monthly_budget_usd != null && (
                    <span className="readout">Budget ${k.monthly_budget_usd}/mo</span>
                  )}
                  <KeyLimitBadge k={k} owner={owner} />
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <KeyLimitsDialog owner={owner} apiKey={limitsFor} onClose={() => setLimitsFor(null)} />
      <ContextConfigDialog
        apiKey={
          contextFor
            ? {
                prefix: contextFor.prefix,
                owner_id: contextFor.owner_id,
                project_name: owner.name,
              }
            : null
        }
        onClose={() => setContextFor(null)}
      />

      <IssueKeyForm
        owner={owner}
        scopes={ctx.scope_options}
        expiryDays={expiryDays}
        atCap={live.length >= owner.max_keys}
        onIssued={onIssued}
      />
    </div>
  );
}

function IssueKeyForm({
  owner,
  scopes,
  expiryDays,
  atCap,
  onIssued,
}: {
  owner: Owner;
  scopes: ScopeOption[];
  expiryDays: number;
  atCap: boolean;
  onIssued: (k: IssuedKey) => void;
}) {
  const confirm = useConfirm();
  const [selected, setSelected] = useState<string[]>(() =>
    scopes.some((s) => s.value === "llm:chat")
      ? ["llm:chat"]
      : scopes.slice(0, 1).map((s) => s.value),
  );
  const [rpm, setRpm] = useState("");
  const [tpm, setTpm] = useState("");
  const [conc, setConc] = useState("");
  const [budget, setBudget] = useState("");
  const [error, setError] = useState<string>();

  const issue = useApiMutation((body: Parameters<typeof issueKey>[0]) => issueKey(body), {
    success: "Key issued. Copy it now; it is shown once.",
    invalidate: [ownerKeysQuery(owner.id).queryKey, ownersQuery.queryKey],
    onSuccess: (res) => onIssued(res),
  });

  const toggle = (v: string, on: boolean) =>
    setSelected((prev) => (on ? [...prev, v] : prev.filter((x) => x !== v)));

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (selected.length === 0) {
      setError("Pick at least one scope.");
      return;
    }
    const budgetText = budget.trim();
    const parsedBudget = budgetText === "" ? null : Number(budgetText);
    if (parsedBudget !== null && (!Number.isFinite(parsedBudget) || parsedBudget < 0)) {
      setError("Monthly budget must be 0 or more.");
      return;
    }
    for (const [label, text] of [
      ["Requests per minute", rpm],
      ["Tokens per minute", tpm],
      ["Max concurrent requests", conc],
    ] as const) {
      const bad = limitError(text);
      if (bad) {
        setError(`${label}: ${bad}`);
        return;
      }
    }
    setError(undefined);
    const ok = await confirm({
      title: "Issue a new API key?",
      body: `Scopes: ${selected.join(", ")}. Existing keys for ${owner.name} will NOT be revoked.${
        expiryDays ? ` Keys expire after ${expiryDays} days (KEY_EXPIRY_DAYS).` : ""
      }`,
      confirmLabel: "Issue key",
    });
    if (!ok) return;
    const num = (s: string) => parseLimit(s) ?? undefined;
    issue.mutate({
      owner: owner.id,
      scopes: selected,
      rate_limit_rpm: num(rpm),
      rate_limit_tpm: num(tpm),
      max_concurrency: num(conc),
      monthly_budget_usd: parsedBudget,
    });
  }

  return (
    <form
      onSubmit={submit}
      className="grid content-start gap-4 rounded-control border border-hairline p-4"
    >
      <h3 className="text-sm font-semibold text-ink">Issue a key</h3>
      {atCap && (
        <p className="text-caption text-warn">
          This project is at its key limit. Revoke a key before issuing another.
        </p>
      )}
      <fieldset className="grid gap-2">
        <legend className="text-caption font-medium text-ink-muted">Scopes</legend>
        {scopes.map((s) => (
          <Checkbox
            key={s.value}
            label={<span className="readout">{s.value}</span>}
            checked={selected.includes(s.value)}
            onChange={(e) => toggle(s.value, e.target.checked)}
          />
        ))}
        <p className="text-caption text-ink-faint">
          {scopes.find((s) => selected.includes(s.value))?.help ?? "Choose what the key may call."}
        </p>
      </fieldset>
      <Field
        label="Requests per minute"
        hint="Blank uses this project's limit, then the gateway default. 0 means unlimited."
      >
        {(p) => (
          <Input
            {...p}
            inputMode="numeric"
            value={rpm}
            onChange={(e) => setRpm(e.target.value)}
            className="readout"
          />
        )}
      </Field>
      <Field
        label="Tokens per minute"
        hint="Blank uses the project, then the gateway default. 0 means unlimited."
      >
        {(p) => (
          <Input
            {...p}
            inputMode="numeric"
            value={tpm}
            onChange={(e) => setTpm(e.target.value)}
            className="readout"
          />
        )}
      </Field>
      <Field
        label="Max concurrent requests"
        hint="Blank uses the project, then the gateway default. 0 means unlimited."
      >
        {(p) => (
          <Input
            {...p}
            inputMode="numeric"
            value={conc}
            onChange={(e) => setConc(e.target.value)}
            className="readout"
          />
        )}
      </Field>
      <Field label="Monthly budget (USD)" hint="Blank means unlimited.">
        {(p) => (
          <Input
            {...p}
            type="number"
            inputMode="decimal"
            min={0}
            step="any"
            placeholder="Unlimited"
            value={budget}
            onChange={(e) => setBudget(e.target.value)}
            className="readout"
          />
        )}
      </Field>
      {error && (
        <p role="alert" className="text-caption text-down">
          {error}
        </p>
      )}
      <Button type="submit" variant="primary" loading={issue.isPending} disabled={atCap}>
        Issue key
      </Button>
    </form>
  );
}

/** The one-time reveal. Closing it without copying loses the key for good. */
export function KeyRevealDialog({
  issued,
  onClose,
  onSnippets,
}: {
  issued: IssuedKey | null;
  onClose: () => void;
  onSnippets: (key: string) => void;
}) {
  return (
    <Dialog
      open={issued !== null}
      onOpenChange={(o) => !o && onClose()}
      title="New API key"
      description="Copy it now. For security it will not be shown again."
      size="md"
      footer={
        <>
          <Button onClick={() => issued && onSnippets(issued.api_key)}>
            <Code2 aria-hidden /> Client setup snippets
          </Button>
          <Button variant="primary" onClick={onClose}>
            Acknowledged and saved
          </Button>
        </>
      }
    >
      {issued && (
        <div className="grid gap-3">
          <div className="flex items-center gap-2 rounded-control border border-hairline bg-inset p-3">
            <code className="readout min-w-0 flex-1 break-all text-sm text-ink">
              {issued.api_key}
            </code>
            <CopyButton value={issued.api_key} label="Copy key" />
          </div>
          <p className="text-caption text-ink-muted">
            Scopes: <span className="readout">{issued.scopes.join(", ")}</span>
            {issued.expires_at ? (
              <>
                {" "}
                · Expires <span className="readout">{fmtAge(issued.expires_at)}</span>
              </>
            ) : (
              " · Never expires"
            )}
          </p>
        </div>
      )}
    </Dialog>
  );
}

/** Edit an issued key's rate limits. Blank returns the key to its project's limit. */
function KeyLimitsDialog({
  owner,
  apiKey,
  onClose,
}: {
  owner: Owner;
  apiKey: ApiKey | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={apiKey !== null}
      onOpenChange={(o) => !o && onClose()}
      title={apiKey ? `Rate limits · ${apiKey.prefix}` : "Rate limits"}
      description="A limit here applies to this key alone and can only be tighter than the project's."
      size="sm"
    >
      {apiKey && <KeyLimitsForm owner={owner} apiKey={apiKey} onDone={onClose} />}
    </Dialog>
  );
}

function KeyLimitsForm({
  owner,
  apiKey,
  onDone,
}: {
  owner: Owner;
  apiKey: ApiKey;
  onDone: () => void;
}) {
  const [rpm, setRpm] = useState(limitToText(apiKey.rate_limit_rpm));
  const [tpm, setTpm] = useState(limitToText(apiKey.rate_limit_tpm));
  const [conc, setConc] = useState(limitToText(apiKey.max_concurrency));
  const refresh = [ownerKeysQuery(owner.id).queryKey, ownersQuery.queryKey];
  const save = useApiMutation(
    () =>
      updateKey(apiKey.prefix, {
        rate_limit_rpm: parseLimit(rpm),
        rate_limit_tpm: parseLimit(tpm),
        max_concurrency: parseLimit(conc),
      }),
    { success: "Key limits updated.", invalidate: refresh },
  );

  function submit(e: FormEvent) {
    e.preventDefault();
    save.mutate();
  }

  return (
    <form onSubmit={submit} className="grid gap-3">
      <LimitBox
        label="Requests per minute"
        value={rpm}
        onChange={setRpm}
        limit={owner.rate_limit_rpm}
      />
      <LimitBox
        label="Tokens per minute"
        value={tpm}
        onChange={setTpm}
        limit={owner.rate_limit_tpm}
      />
      <LimitBox
        label="Max concurrent requests"
        value={conc}
        onChange={setConc}
        limit={owner.max_concurrency}
      />
      <div className="flex justify-end gap-2 border-t border-hairline pt-4">
        <Button onClick={onDone}>Cancel</Button>
        <Button type="submit" variant="primary" loading={save.isPending}>
          Save limits
        </Button>
      </div>
    </form>
  );
}

/** One numeric limit box for a key, with the project value it falls back to. */
function LimitBox({
  label,
  value,
  onChange,
  limit,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  limit: number | null | undefined;
}) {
  return (
    <Field
      label={label}
      hint={`Blank inherits the project (${limit == null ? "gateway default" : limit}); 0 is unlimited.`}
    >
      {(p) => (
        <Input
          {...p}
          type="number"
          min={0}
          className="readout"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </Field>
  );
}

/** The limits a key is held to; "(project)" marks anything it inherits. */
function KeyLimitBadge({ k, owner }: { k: ApiKey; owner: Owner }) {
  const lim = keyLimitSummary(k, owner);
  if (!lim) return null;
  return (
    <span className="readout">
      {lim.parts.join(" · ")}
      {lim.inherited && <span className="text-ink-faint"> (project)</span>}
    </span>
  );
}
