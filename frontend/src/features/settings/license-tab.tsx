import { useQuery } from "@tanstack/react-query";
import { RefreshCw, ShieldCheck, Unlink } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { api } from "@/lib/api";
import { parseUtc } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { type LicenseStatus, licenseQuery, settingsKeys } from "./api";
import { quotaLabel, tierLabel } from "./logic";

const PLANS = [
  {
    id: "community",
    name: "Community",
    price: "Free",
    note: "No license key required.",
    tone: "text-ink",
  },
  {
    id: "pro",
    name: "Pro",
    price: "Paid",
    note: "Exact quotas are granted per license by the licensing server.",
    tone: "text-accent-fg",
  },
  {
    id: "enterprise",
    name: "Enterprise",
    price: "Custom",
    note: "Unlimited backends and keys.",
    tone: "text-ok",
  },
] as const;

const when = (v: string | null) => {
  const d = parseUtc(v);
  return d ? d.toLocaleString() : "Not set";
};

/** Every write here changes capabilities, so it also refreshes the UI context. */
const LICENSE_CHANGED = [settingsKeys.license, ["ui-context"]];

export function LicenseTab() {
  const license = useQuery(licenseQuery);
  const confirm = useConfirm();
  const [upgradeOpen, setUpgradeOpen] = useState(false);

  const refresh = useApiMutation(
    () => api<LicenseStatus>("/admin/license/refresh", { method: "POST" }),
    {
      success: "License re-validated",
      invalidate: LICENSE_CHANGED,
    },
  );
  const deactivate = useApiMutation(
    () => api<{ success: boolean }>("/admin/license/deactivate", { method: "POST" }),
    {
      onSuccess: (r) => {
        if (r.success) toast.success("Seat released. The gateway is back on Community.");
        else toast.error("The licensing server did not confirm the release. Try again.");
      },
      invalidate: LICENSE_CHANGED,
    },
  );

  const onDeactivate = async () => {
    const ok = await confirm({
      title: "Deactivate this license?",
      body: "This frees the seat and drops the gateway to Community limits. Plan features turn off until you activate a key again.",
      confirmLabel: "Deactivate",
      danger: true,
    });
    if (ok) deactivate.mutate(undefined);
  };

  if (license.isPending) {
    return (
      <Panel className="grid gap-2 p-4">
        <Skeleton className="h-10" />
        <Skeleton className="h-24" />
      </Panel>
    );
  }
  if (license.isError) {
    return (
      <Panel className="p-4">
        <p className="text-sm">
          Couldn't load the license. {license.error instanceof Error ? license.error.message : ""}
        </p>
        <Button className="mt-3" onClick={() => license.refetch()}>
          Try again
        </Button>
      </Panel>
    );
  }

  const L = license.data;
  const features = Object.entries(L.capability_labels);
  const tier = L.tier;

  return (
    <div className="grid gap-4">
      <Panel>
        <PanelHeader
          title="License and subscription"
          description="Enterprise seat activation, offline leases and plan entitlements."
          icon={<ShieldCheck aria-hidden />}
          actions={
            <>
              <Button size="sm" variant="primary" onClick={() => setUpgradeOpen(true)}>
                Upgrade
              </Button>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => refresh.mutate(undefined)}
                loading={refresh.isPending}
              >
                <RefreshCw aria-hidden />
                Refresh
              </Button>
              {!L.is_community && (
                <Button
                  size="sm"
                  variant="ghost"
                  className="text-down"
                  onClick={onDeactivate}
                  loading={deactivate.isPending}
                >
                  <Unlink aria-hidden />
                  Deactivate
                </Button>
              )}
            </>
          }
        />
        <dl className="grid gap-4 p-4 sm:grid-cols-2">
          <div>
            <dt className="sign text-ink-muted">Plan</dt>
            <dd className="mt-1">
              <Badge tone={tier === "enterprise" ? "ok" : tier === "pro" ? "accent" : "neutral"}>
                {tierLabel(tier)}
              </Badge>{" "}
              {L.is_valid ? (
                <StatusBadge health="ok" label="Valid" />
              ) : (
                <StatusBadge health="down" label="Invalid" />
              )}
            </dd>
          </div>
          <div>
            <dt className="sign text-ink-muted">License key</dt>
            <dd className="readout mt-1 break-all text-sm">{L.key_masked}</dd>
          </div>
          <div>
            <dt className="sign text-ink-muted">Hardware fingerprint</dt>
            <dd className="mt-1 flex items-center gap-1">
              <span className="readout break-all text-sm">{L.hardware_id}</span>
              <CopyButton value={L.hardware_id} label="Copy hardware ID" />
            </dd>
          </div>
          <div>
            <dt className="sign text-ink-muted">Lease expires</dt>
            <dd className="readout mt-1 text-sm">{when(L.lease_expires_at)}</dd>
          </div>
          <div>
            <dt className="sign text-ink-muted">Grace period ends</dt>
            <dd className="readout mt-1 text-sm">{when(L.grace_expires_at)}</dd>
          </div>
          <div>
            <dt className="sign text-ink-muted">Last validated</dt>
            <dd className="readout mt-1 text-sm">{when(L.last_validated_at)}</dd>
          </div>
          {L.last_error && (
            <div className="sm:col-span-2">
              <dt className="sign text-down">Last error</dt>
              <dd className="mt-1 text-sm">
                {L.last_error}
                {L.last_error_code && (
                  <span className="readout ml-2 text-micro text-ink-muted">
                    {L.last_error_code}
                  </span>
                )}
              </dd>
            </div>
          )}
        </dl>
      </Panel>

      <Panel>
        <PanelHeader
          title="Plan entitlements"
          description="What this seat allows. Unlimited means no cap."
        />
        <div className="grid gap-4 p-4 sm:grid-cols-3">
          <div>
            <p className="sign text-ink-muted">Model servers</p>
            <p className="readout mt-1 text-xl font-bold">
              {quotaLabel(L.effective_limits.max_backends)}
            </p>
          </div>
          <div>
            <p className="sign text-ink-muted">API keys</p>
            <p className="readout mt-1 text-xl font-bold">
              {quotaLabel(L.effective_limits.max_keys)}
            </p>
          </div>
        </div>
        <div className="border-t border-hairline p-4">
          <p className="sign mb-2 text-ink-muted">Active features</p>
          {features.length === 0 ? (
            <p className="text-sm text-ink-muted">No gated features reported.</p>
          ) : (
            <ul className="grid gap-2 sm:grid-cols-2">
              {features.map(([key, label]) => {
                const on = L.capabilities[key] !== false;
                const health: Health = on ? "ok" : "idle";
                return (
                  <li
                    key={key}
                    className="flex items-center justify-between gap-3 rounded-control bg-inset px-3 py-2 text-sm"
                  >
                    <span>{label}</span>
                    <StatusBadge health={health} label={on ? "On" : "Locked"} />
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </Panel>

      <UpgradeDialog open={upgradeOpen} onOpenChange={setUpgradeOpen} hardwareId={L.hardware_id} />
    </div>
  );
}

function UpgradeDialog({
  open,
  onOpenChange,
  hardwareId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  hardwareId: string;
}) {
  const [key, setKey] = useState("");
  const [replace, setReplace] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const activate = useApiMutation(
    () =>
      api<LicenseStatus>("/admin/license/upgrade", {
        method: "POST",
        body: { license_key: key.trim(), replace_seat: replace },
      }),
    {
      success: "License activated. Entitlements apply now.",
      invalidate: LICENSE_CHANGED,
      onSuccess: () => {
        setKey("");
        setReplace(false);
        onOpenChange(false);
      },
    },
  );

  const submit = () => {
    if (!key.trim()) {
      setError("Paste the license key issued for this gateway.");
      return;
    }
    setError(null);
    activate.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title="Upgrade the plan"
      description="Choose a plan, get your key from the Licencia portal, then activate it here. The key is checked online before anything changes."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" onClick={submit} loading={activate.isPending}>
            Activate key
          </Button>
        </>
      }
    >
      <div className="grid gap-5">
        <div className="grid gap-3 sm:grid-cols-3">
          {PLANS.map((p) => (
            <div key={p.id} className="rounded-panel border border-hairline bg-inset p-3">
              <p className={`text-sm font-bold ${p.tone}`}>{p.name}</p>
              <p className="readout mt-1 text-lg font-bold">{p.price}</p>
              <p className="mt-2 text-micro text-ink-muted">{p.note}</p>
            </div>
          ))}
        </div>

        <Field
          label="License key"
          error={error ?? undefined}
          hint="For example LCG-PRO-XXXX-XXXX-XXXX."
        >
          {(p) => (
            <Input
              {...p}
              className="readout"
              autoComplete="off"
              spellCheck={false}
              value={key}
              onChange={(e) => setKey(e.target.value)}
            />
          )}
        </Field>

        <Checkbox
          label="Replace the seat already active on this gateway"
          checked={replace}
          onChange={(e) => setReplace(e.target.checked)}
        />

        <div className="flex flex-wrap items-center gap-2 text-caption text-ink-muted">
          <span>This gateway's hardware ID, if the portal asks for it:</span>
          <span className="readout text-ink">{hardwareId}</span>
          <CopyButton value={hardwareId} label="Copy hardware ID" />
        </div>
      </div>
    </Dialog>
  );
}
