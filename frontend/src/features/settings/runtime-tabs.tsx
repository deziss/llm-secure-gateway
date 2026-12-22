import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { hasCap, type UIContext } from "@/features/session/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { ClientProfilesPanel } from "./client-profiles-panel";
import { SettingSwitch, type SettingValues, useSaveSetting } from "./controls";
import { GuardrailPacksPanel } from "./guardrail-packs-panel";
import { clampExpiryDays, validateWebhookUrl } from "./logic";
import { MediaBridgesPanel } from "./media-bridges-panel";
import { Divider } from "./parts";

const ROUTING = [
  {
    key: "ENABLE_MODEL_FEDERATION",
    label: "Model federation",
    description: "Unify distributed backends into a single API namespace.",
  },
  {
    key: "ENABLE_EXPERIMENTAL_ROUTING",
    label: "Predictive load balancing",
    description: "Route by observed latency and queue depth, not only by weight.",
  },
  {
    key: "ENABLE_FAST_PATH_OPTIMIZATIONS",
    label: "Fast-path request engine",
    description: "Skip non-essential work for simple requests.",
  },
  {
    key: "ENABLE_PROTOCOL_TRANSLATION",
    label: "Format translation bridge",
    description: "Translate between OpenAI and Anthropic request formats when a server needs it.",
  },
  {
    key: "ENABLE_THINKING_NORMALIZATION",
    label: "Reasoning block normalizer",
    description: "Extract and normalize reasoning blocks in model output.",
  },
] as const;

const STRATEGIES = [
  {
    value: "",
    label: "Default",
    hint: "First server that lists the model, or least busy when predictive load balancing is on.",
  },
  {
    value: "least_busy",
    label: "Least busy",
    hint: "Fewest requests in flight, adjusted by weight and latency.",
  },
  {
    value: "weighted_random",
    label: "Weighted random",
    hint: "Random pick, weighted by server weight and recent latency.",
  },
  {
    value: "gpu_aware",
    label: "GPU aware",
    hint: "Scores KV cache, queue depth, free GPU memory and latency from live metrics.",
  },
  {
    value: "cost_aware",
    label: "Cost aware",
    hint: "Cheapest healthy server for the model, with a latency and queue tiebreak.",
  },
  {
    value: "prefix_aware",
    label: "Prefix-cache aware",
    hint: "Keeps each conversation on the vLLM or SGLang replica that already holds its prompt cache, and moves it when that replica is overloaded.",
  },
] as const;

function strategyOf(stored: string | undefined): string {
  const v = (stored ?? "").trim().toLowerCase().replace(/-/g, "_");
  if (v === "queue_aware") return "least_busy";
  if (v === "random") return "weighted_random";
  if (v === "infra_aware") return "gpu_aware";
  return STRATEGIES.some((s) => s.value === v) ? v : "";
}

function AffinityNumber({
  settingKey,
  values,
  label,
  hint,
  fallback,
  min,
  max,
}: {
  settingKey: string;
  values: SettingValues;
  label: string;
  hint: string;
  fallback: string;
  min: number;
  max: number;
}) {
  const save = useSaveSetting();
  const stored = values.get(settingKey) ?? fallback;
  const [draft, setDraft] = useState(stored);
  const [error, setError] = useState<string | null>(null);
  const commit = () => {
    const n = Number(draft);
    if (draft.trim() === "" || !Number.isFinite(n) || n < min || n > max) {
      setError(`Enter a number from ${min} to ${max}.`);
      return;
    }
    setError(null);
    if (String(n) !== stored) save.mutate({ key: settingKey, value: String(n) });
  };
  return (
    <Field label={label} hint={hint} error={error ?? undefined}>
      {(p) => (
        <Input
          {...p}
          type="number"
          min={min}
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

function RoutingStrategy({ values }: { values: SettingValues }) {
  const save = useSaveSetting("Routing strategy saved");
  const strategy = strategyOf(values.get("ROUTING_STRATEGY"));
  const hint = STRATEGIES.find((s) => s.value === strategy)?.hint ?? "";
  return (
    <div className="grid gap-4">
      <Field label="Routing strategy" hint={hint}>
        {(p) => (
          <Select
            {...p}
            value={strategy || "default"}
            disabled={save.isPending}
            onChange={(e) => {
              const v = e.target.value === "default" ? "" : e.target.value;
              if (v !== strategy) save.mutate({ key: "ROUTING_STRATEGY", value: v });
            }}
          >
            {STRATEGIES.map((s) => (
              <option key={s.value || "default"} value={s.value || "default"}>
                {s.label}
              </option>
            ))}
          </Select>
        )}
      </Field>
      {strategy === "prefix_aware" && (
        <div className="grid gap-4 sm:grid-cols-2">
          <AffinityNumber
            settingKey="PREFIX_AFFINITY_TTL_S"
            values={values}
            label="Affinity memory, seconds"
            hint="How long a conversation stays pinned after its last request. 10 to 86400."
            fallback="600"
            min={10}
            max={86400}
          />
          <AffinityNumber
            settingKey="PREFIX_AFFINITY_MAX_KV_PCT"
            values={values}
            label="Move when KV cache reaches, %"
            hint="Above this, or with a queue over twice the quietest replica's, the request goes to the next replica."
            fallback="90"
            min={1}
            max={100}
          />
        </div>
      )}
    </div>
  );
}

export function RoutingTab({ values }: { values: SettingValues }) {
  return (
    <div className="grid gap-4">
      <Panel>
        <PanelHeader
          title="Routing strategy"
          description="How the gateway picks a server when several serve the same model."
        />
        <div className="p-4">
          <RoutingStrategy values={values} />
        </div>
      </Panel>
      <Panel>
        <PanelHeader
          title="Discovery and routing"
          description="How requests find and reach model servers."
        />
        <div className="grid gap-5 p-4">
          {ROUTING.map((r, i) => (
            <div key={r.key} className="grid gap-5">
              {i > 0 && <Divider />}
              <SettingSwitch
                settingKey={r.key}
                values={values}
                label={r.label}
                description={r.description}
              />
            </div>
          ))}
        </div>
      </Panel>
      <Panel>
        <PanelHeader title="System resilience" description="Recovery when a provider fails." />
        <div className="grid gap-5 p-4">
          <SettingSwitch
            settingKey="ENABLE_RETRY_BACKOFF"
            values={values}
            label="Exponential backoff retries"
            description="Automatic recovery from transient provider failures."
          />
          <Divider />
          <SettingSwitch
            settingKey="LOOP_GUARD_ENABLED"
            values={values}
            defaultOn
            label="Tool-call loop breaker"
            description="When an agent repeats the same tool call with the same arguments, warn the model after 3 repeats and end the step after 6 instead of calling the model again."
          />
        </div>
      </Panel>
      <MediaBridgesPanel values={values} />
      <ClientProfilesPanel />
    </div>
  );
}

type CacheScope = "project" | "key" | "shared";

const SCOPE_OPTIONS: readonly { value: CacheScope; label: string }[] = [
  { value: "project", label: "Per project" },
  { value: "key", label: "Per API key" },
  { value: "shared", label: "Shared" },
];

const SCOPE_HINT: Record<CacheScope, string> = {
  project: "Each project only sees its own cached answers. Recommended.",
  key: "Each API key has its own cache, so teams inside one project do not share answers.",
  shared:
    "Every project can receive answers cached by any other project. Use only for public, non-personal content such as FAQ bots.",
};

export function CachingTab({ values }: { values: SettingValues }) {
  const save = useSaveSetting();
  const confirm = useConfirm();
  const purge = useApiMutation(
    () =>
      api<{ purged: { memory: number; redis: number; db: number } }>("/admin/cache/purge", {
        method: "POST",
      }),
    {
      success: (r) =>
        `Cache cleared: ${r.purged.db} stored, ${r.purged.redis} Redis, ${r.purged.memory} in memory`,
    },
  );
  const stored = values.get("CACHE_SCOPE");
  const scope: CacheScope = stored === "key" || stored === "shared" ? stored : "project";

  const onScope = async (next: CacheScope) => {
    if (next === scope) return;
    if (next === "shared") {
      const ok = await confirm({
        title: "Share cached answers across projects?",
        body: SCOPE_HINT.shared,
        confirmLabel: "Share cache",
        danger: true,
      });
      if (!ok) return;
    }
    save.mutate({ key: "CACHE_SCOPE", value: next });
  };

  const onPurge = async () => {
    const ok = await confirm({
      title: "Clear the response cache?",
      body: "Deletes every cached answer in Redis, the database and each replica's memory. Requests go to the models until the cache fills again.",
      confirmLabel: "Clear cache",
      danger: true,
    });
    if (ok) purge.mutate(undefined);
  };

  return (
    <Panel>
      <PanelHeader
        title="Performance and response caching"
        description="Reuse answers to repeated requests. Cached answers are served only after the caller's model and endpoint permissions are checked."
      />
      <div className="grid gap-5 p-4">
        <SettingSwitch
          settingKey="ENABLE_EXACT_CACHE"
          values={values}
          label="Deterministic exact caching"
          description="Exact match on model and every answer-changing field (tools, response format, sampling), for low-temperature requests."
        />
        <Divider />
        <SettingSwitch
          settingKey="ENABLE_SEMANTIC_CACHE"
          values={values}
          label="Semantic vector caching"
          description="Reuse answers to similar prompts. Never used for tool calls or structured output."
        />
        <Divider />
        <div className="grid gap-1.5">
          <span className="text-sm font-medium text-ink">Who shares cached answers</span>
          <Segmented<CacheScope>
            label="Cache scope"
            value={scope}
            options={SCOPE_OPTIONS}
            onChange={onScope}
          />
          <p
            className={
              scope === "shared" ? "text-caption text-down" : "text-caption text-ink-faint"
            }
          >
            {SCOPE_HINT[scope]} Callers can narrow it further with the{" "}
            <code className="font-mono">X-Gateway-Cache-Namespace</code> header.
          </p>
        </div>
        <Divider />
        <SettingSwitch
          settingKey="VLLM_CACHE_SALT"
          values={values}
          label="Isolate vLLM prefix cache"
          description="Sends a per-partition cache_salt to vLLM servers so one project cannot detect another's prompts from response timing. Projects stop sharing prompt-prefix reuse, so first-token latency can rise when they send the same long system prompt."
        />
        <Divider />
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="grid gap-0.5">
            <span className="text-sm font-medium text-ink">Clear cached answers</span>
            <span className="text-caption text-ink-faint">
              Entries from older versions are cleared automatically after an upgrade.
            </span>
          </div>
          <Button variant="danger" loading={purge.isPending} onClick={onPurge}>
            Clear cache
          </Button>
        </div>
      </div>
    </Panel>
  );
}

export function ComplianceTab({ ctx, values }: { ctx: UIContext; values: SettingValues }) {
  const saveExpiry = useSaveSetting();
  const saveWebhook = useSaveSetting();
  const [expiry, setExpiry] = useState(() =>
    String(clampExpiryDays(values.get("KEY_EXPIRY_DAYS") ?? "0")),
  );
  const [webhook, setWebhook] = useState(() => values.get("WEBHOOK_URL") ?? "");
  const [webhookError, setWebhookError] = useState<string | null>(null);
  const alerts = hasCap(ctx, "alert_center");

  const commitExpiry = () => {
    const days = clampExpiryDays(expiry);
    setExpiry(String(days));
    if (String(days) === String(clampExpiryDays(values.get("KEY_EXPIRY_DAYS") ?? "0"))) return;
    saveExpiry.mutate(
      { key: "KEY_EXPIRY_DAYS", value: String(days) },
      {
        onSuccess: () =>
          toast.success(
            days > 0 ? `New keys will expire in ${days} days` : "Key auto-rotation disabled",
          ),
      },
    );
  };

  const commitWebhook = () => {
    const err = validateWebhookUrl(webhook);
    setWebhookError(err);
    if (err) return;
    const url = webhook.trim();
    if (url === (values.get("WEBHOOK_URL") ?? "").trim()) return;
    saveWebhook.mutate(
      { key: "WEBHOOK_URL", value: url },
      {
        onSuccess: () => toast.success(url ? "Webhook URL configured" : "Webhooks disabled"),
      },
    );
  };

  return (
    <div className="grid gap-4">
      <Panel>
        <PanelHeader
          title="Compliance and audit"
          description="What the gateway records and for how long keys live."
        />
        <div className="grid gap-5 p-4">
          <SettingSwitch
            settingKey="ENABLE_AUDIT_DB"
            values={values}
            label="Persistent audit trail"
            description="Write audit events to the database as well as to stdout. The Audit history page reads from the database."
          />
          <Divider />
          <Field
            label="API key auto-rotation, days"
            hint="0 disables rotation. New keys expire after this many days. Up to 365."
          >
            {(p) => (
              <Input
                {...p}
                type="number"
                min={0}
                max={365}
                step={1}
                className="readout max-w-32"
                value={expiry}
                onChange={(e) => setExpiry(e.target.value)}
                onBlur={commitExpiry}
                onKeyDown={(e) => e.key === "Enter" && commitExpiry()}
              />
            )}
          </Field>
        </div>
      </Panel>

      {alerts ? (
        <Panel>
          <PanelHeader
            title="Webhook notifications"
            description="Send alerts to an HTTP endpoint when a rule fires."
          />
          <div className="grid gap-3 p-4">
            <Field
              label="Webhook URL"
              error={webhookError ?? undefined}
              hint="Leave blank to disable webhooks."
            >
              {(p) => (
                <Input
                  {...p}
                  className="readout"
                  inputMode="url"
                  autoComplete="off"
                  placeholder="https://hooks.example.com/alerts"
                  value={webhook}
                  onChange={(e) => setWebhook(e.target.value)}
                  onBlur={commitWebhook}
                  onKeyDown={(e) => e.key === "Enter" && commitWebhook()}
                />
              )}
            </Field>
            <div>
              <Button
                size="sm"
                variant="secondary"
                onClick={commitWebhook}
                loading={saveWebhook.isPending}
              >
                Save webhook
              </Button>
            </div>
          </div>
        </Panel>
      ) : (
        <Panel className="p-4 text-sm text-ink-muted">
          Webhook notifications are locked on this plan.{" "}
          <Link to="/settings" search={{ tab: "license" }} className="underline">
            Manage license
          </Link>
        </Panel>
      )}

      <GuardrailPacksPanel values={values} />
    </div>
  );
}
