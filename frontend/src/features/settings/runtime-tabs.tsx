import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { hasCap, type UIContext } from "@/features/session/api";
import { ClientProfilesPanel } from "./client-profiles-panel";
import { SettingSwitch, type SettingValues, useSaveSetting } from "./controls";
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

export function RoutingTab({ values }: { values: SettingValues }) {
  return (
    <div className="grid gap-4">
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
        <div className="p-4">
          <SettingSwitch
            settingKey="ENABLE_RETRY_BACKOFF"
            values={values}
            label="Exponential backoff retries"
            description="Automatic recovery from transient provider failures."
          />
        </div>
      </Panel>
      <MediaBridgesPanel values={values} />
      <ClientProfilesPanel />
    </div>
  );
}

export function CachingTab({ values }: { values: SettingValues }) {
  return (
    <Panel>
      <PanelHeader
        title="Performance and response caching"
        description="Reuse answers to repeated requests."
      />
      <div className="grid gap-5 p-4">
        <SettingSwitch
          settingKey="ENABLE_EXACT_CACHE"
          values={values}
          label="Deterministic exact caching"
          description="Exact SHA-256 match caching across Redis and in-memory tiers, for low-temperature requests."
        />
        <Divider />
        <SettingSwitch
          settingKey="ENABLE_SEMANTIC_CACHE"
          values={values}
          label="Semantic vector caching"
          description="Reuse answers to similar prompts by embedding similarity."
        />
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
    </div>
  );
}
