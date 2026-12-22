import { queryOptions, useQuery } from "@tanstack/react-query";
import { FlaskConical, KeyRound, Pencil, Plus, ShieldAlert, Trash2, X } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { hasCap, type UIContext } from "@/features/session/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import {
  EMPTY_SSO,
  SSO_ROLES,
  type SsoForm,
  type SsoProvider,
  ssoFormFrom,
  toSsoPayload,
  validateSso,
} from "./logic";
import { SamlProvidersPanel, ScimTokensPanel } from "./saml-scim-panels";

export interface SsoSettings {
  sso_only: boolean;
  sso_only_active: boolean;
  break_glass_emails: string[];
  emergency_password_login: boolean;
}

interface SsoTestResult {
  ok: boolean;
  error?: string;
  issuer?: string;
  signing_keys?: number;
  signing_algs?: string[];
  end_session_endpoint?: string | null;
  warnings: string[];
  redirect_uri: string;
}

export const ssoKeys = {
  providers: ["sso", "providers"] as const,
  settings: ["sso", "settings"] as const,
  identities: ["sso", "identities"] as const,
};

const providersQuery = queryOptions({
  queryKey: ssoKeys.providers,
  queryFn: () => api<SsoProvider[]>("/admin/sso-providers"),
});

const ssoSettingsQuery = queryOptions({
  queryKey: ssoKeys.settings,
  queryFn: () => api<SsoSettings>("/admin/sso-providers/settings"),
});

/** user id -> provider ids; used by the users page SSO badge. */
export const ssoIdentitiesQuery = queryOptions({
  queryKey: ssoKeys.identities,
  queryFn: () => api<Record<string, string[]>>("/admin/sso-providers/identities"),
  staleTime: 60_000,
});

const CHANGED = [ssoKeys.providers, ssoKeys.settings, ["ui-context"]];

export function SsoTab({ ctx }: { ctx: UIContext }) {
  if (!hasCap(ctx, "sso")) {
    return (
      <Panel className="grid gap-2 p-4">
        <p className="flex items-center gap-2 text-sm font-medium text-ink">
          <KeyRound className="size-4 text-accent-fg" aria-hidden /> Single sign-on needs a Pro or
          Enterprise license
        </p>
        <p className="text-caption text-ink-muted">
          Activate a key under Settings, License to sign users in with Keycloak, Entra ID, Okta,
          Google or any OpenID Connect provider.
        </p>
      </Panel>
    );
  }
  return (
    <div className="grid gap-4">
      <ProvidersPanel />
      <SsoOnlyPanel />
      <SamlProvidersPanel />
      <ScimTokensPanel />
    </div>
  );
}

function ProvidersPanel() {
  const providers = useQuery(providersQuery);
  const confirm = useConfirm();
  const [editing, setEditing] = useState<SsoProvider | "new" | null>(null);
  const [testResult, setTestResult] = useState<{ id: string; r: SsoTestResult } | null>(null);

  const remove = useApiMutation(
    (id: string) => api(`/admin/sso-providers/${encodeURIComponent(id)}`, { method: "DELETE" }),
    { success: "Provider deleted.", invalidate: CHANGED },
  );
  const test = useApiMutation(
    (id: string) =>
      api<SsoTestResult>(`/admin/sso-providers/${encodeURIComponent(id)}/test`, {
        method: "POST",
      }),
    { onSuccess: (r, id) => setTestResult({ id, r }) },
  );

  return (
    <Panel>
      <PanelHeader
        icon={<KeyRound />}
        title="Identity providers"
        description="OpenID Connect providers users can sign in with. Each one gets its own button on the sign-in page."
        actions={
          <Button size="sm" variant="primary" onClick={() => setEditing("new")}>
            <Plus aria-hidden /> Add provider
          </Button>
        }
      />
      {providers.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : providers.isError ? (
        <p className="p-4 text-sm text-down">Couldn't load providers. {providers.error.message}</p>
      ) : providers.data.length === 0 ? (
        <EmptyState title="No identity provider yet">
          Add Keycloak, Entra ID, Okta, Google or Authentik. docs/SSO.md has step-by-step setup for
          each.
        </EmptyState>
      ) : (
        <ul className="divide-y divide-hairline">
          {providers.data.map((p) => (
            <li key={p.id} className="grid gap-2 px-4 py-3">
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <p className="flex items-center gap-2 text-sm font-medium text-ink">
                    {p.label}
                    <Badge tone={p.enabled ? "ok" : "neutral"}>
                      {p.enabled ? "Enabled" : "Disabled"}
                    </Badge>
                  </p>
                  <p className="truncate text-caption text-ink-muted">
                    {p.id} · {p.issuer}
                  </p>
                </div>
                <RowActions
                  actions={[
                    {
                      icon: FlaskConical,
                      label: "Test connection",
                      onClick: () => test.mutate(p.id),
                      loading: test.isPending && test.variables === p.id,
                    },
                    { icon: Pencil, label: "Edit", onClick: () => setEditing(p) },
                    {
                      icon: Trash2,
                      label: "Delete",
                      tone: "danger",
                      onClick: async () => {
                        const ok = await confirm({
                          title: `Delete ${p.label}?`,
                          body: "Users linked to this provider keep their accounts but lose this sign-in method.",
                          confirmLabel: "Delete",
                          danger: true,
                        });
                        if (ok) remove.mutate(p.id);
                      },
                    },
                  ]}
                />
              </div>
              <RedirectUri value={p.redirect_uri} />
              {testResult?.id === p.id && <TestResult r={testResult.r} />}
            </li>
          ))}
        </ul>
      )}
      {editing && (
        <ProviderDialog
          provider={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </Panel>
  );
}

function RedirectUri({ value }: { value: string }) {
  return (
    <div className="flex items-center gap-2 rounded-control bg-inset px-2 py-1">
      <span className="shrink-0 text-caption text-ink-muted">Redirect URI</span>
      <code className="min-w-0 flex-1 truncate text-caption text-ink">{value}</code>
      <CopyButton value={value} label="Copy redirect URI" />
    </div>
  );
}

function TestResult({ r }: { r: SsoTestResult }) {
  if (!r.ok) {
    return (
      <p role="status" className="rounded-control bg-down-soft p-2 text-caption text-down">
        Test failed: {r.error}
      </p>
    );
  }
  return (
    <div role="status" className="grid gap-1 rounded-control bg-ok-soft p-2 text-caption text-ok">
      <p>
        Discovery and signing keys OK: {r.signing_keys} key(s), algorithms{" "}
        {(r.signing_algs ?? []).join(", ") || "not advertised"}.
      </p>
      {r.warnings.map((w) => (
        <p key={w} className="text-warn">
          {w}
        </p>
      ))}
    </div>
  );
}

function ProviderDialog({
  provider,
  onClose,
}: {
  provider: SsoProvider | null;
  onClose: () => void;
}) {
  const mode = provider ? "edit" : "create";
  const [v, setV] = useState<SsoForm>(() => (provider ? ssoFormFrom(provider) : EMPTY_SSO));
  const [errors, setErrors] = useState<Partial<Record<keyof SsoForm, string>>>({});
  const set = <K extends keyof SsoForm>(k: K, val: SsoForm[K]) => setV((s) => ({ ...s, [k]: val }));

  const save = useApiMutation(
    () =>
      provider
        ? api(`/admin/sso-providers/${encodeURIComponent(provider.id)}`, {
            method: "PUT",
            body: toSsoPayload(v, "edit"),
          })
        : api("/admin/sso-providers", { method: "POST", body: toSsoPayload(v, "create") }),
    {
      success: provider ? "Provider saved." : "Provider added.",
      invalidate: CHANGED,
      onSuccess: onClose,
    },
  );

  const submit = () => {
    const e = validateSso(v, mode);
    setErrors(e);
    if (Object.keys(e).length === 0) save.mutate(undefined);
  };

  const text = (
    k: keyof SsoForm,
    label: string,
    hint?: string,
    extra?: { placeholder?: string; type?: string },
  ) => (
    <Field label={label} hint={hint} error={errors[k]}>
      {(p) => (
        <Input
          {...p}
          type={extra?.type ?? "text"}
          placeholder={extra?.placeholder}
          value={String(v[k] ?? "")}
          onChange={(e) => set(k, e.target.value as never)}
          autoComplete="off"
        />
      )}
    </Field>
  );

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      size="lg"
      title={provider ? `Edit ${provider.label}` : "Add identity provider"}
      description="Register the gateway as a confidential OpenID Connect client (authorization code + PKCE) at your provider first."
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" loading={save.isPending} onClick={submit}>
            {provider ? "Save" : "Add provider"}
          </Button>
        </>
      }
    >
      <div className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          {mode === "create"
            ? text("id", "ID", "Used in the redirect URI. Cannot change later.", {
                placeholder: "keycloak",
              })
            : null}
          {text("label", "Button label", undefined, { placeholder: "Company SSO" })}
        </div>
        {provider && <RedirectUri value={provider.redirect_uri} />}
        {text(
          "issuer",
          "Issuer URL",
          "Exactly as the provider's discovery document reports it. Entra multi-tenant: https://login.microsoftonline.com/{tenantid}/v2.0",
          { placeholder: "https://sso.example.com/realms/acme" },
        )}
        {text(
          "discoveryUrl",
          "Discovery URL (optional)",
          "Leave empty to use issuer + /.well-known/openid-configuration.",
        )}
        <div className="grid gap-4 sm:grid-cols-2">
          {text("clientId", "Client ID")}
          {text(
            "clientSecret",
            "Client secret",
            provider?.has_client_secret
              ? "Stored encrypted. Leave as is to keep it, or paste a new one."
              : "Leave empty for a public client (PKCE only).",
            { type: "password" },
          )}
        </div>
        <div className="grid gap-4 sm:grid-cols-3">
          {text("scopes", "Scopes")}
          {text("emailClaim", "Email claim")}
          {text("groupsClaim", "Groups claim", "Dotted path, e.g. realm_access.roles")}
        </div>
        {text(
          "algs",
          "Allowed signing algorithms",
          "Asymmetric only. HS256 and none are always refused.",
        )}

        <fieldset className="grid gap-2">
          <legend className="text-sm font-medium text-ink">Role mapping</legend>
          <p className="text-caption text-ink-muted">
            Users get the highest role any of their groups maps to, re-checked at every sign-in. The
            last active admin is never demoted.
          </p>
          {v.mappings.map((m, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: editable rows without stable ids
            <div key={i} className="flex items-center gap-2">
              <Input
                aria-label={`Group ${i + 1}`}
                placeholder="gateway-admins"
                value={m.group}
                onChange={(e) =>
                  set(
                    "mappings",
                    v.mappings.map((x, j) => (j === i ? { ...x, group: e.target.value } : x)),
                  )
                }
              />
              <Select
                aria-label={`Role for group ${i + 1}`}
                className="w-40"
                value={m.role}
                onChange={(e) =>
                  set(
                    "mappings",
                    v.mappings.map((x, j) => (j === i ? { ...x, role: e.target.value } : x)),
                  )
                }
              >
                {SSO_ROLES.map((r) => (
                  <option key={r} value={r}>
                    {r.toLowerCase()}
                  </option>
                ))}
              </Select>
              <Button
                size="icon"
                variant="ghost"
                aria-label={`Remove mapping ${i + 1}`}
                onClick={() =>
                  set(
                    "mappings",
                    v.mappings.filter((_, j) => j !== i),
                  )
                }
              >
                <X aria-hidden />
              </Button>
            </div>
          ))}
          {errors.mappings && <p className="text-caption text-down">{errors.mappings}</p>}
          <div className="flex flex-wrap items-end gap-4">
            <Button
              size="sm"
              onClick={() => set("mappings", [...v.mappings, { group: "", role: "VIEWER" }])}
            >
              <Plus aria-hidden /> Add mapping
            </Button>
            <Field label="Default role (no group matched)">
              {(p) => (
                <Select
                  {...p}
                  className="w-40"
                  value={v.defaultRole}
                  onChange={(e) => set("defaultRole", e.target.value)}
                >
                  {SSO_ROLES.map((r) => (
                    <option key={r} value={r}>
                      {r.toLowerCase()}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          </div>
          <Checkbox
            label="Deny sign-in when no group matches"
            checked={v.requireGroupMatch}
            onChange={(e) => set("requireGroupMatch", e.target.checked)}
          />
        </fieldset>

        <div className="grid gap-4 sm:grid-cols-2">
          {text("domains", "Allowed email domains", "Comma separated. Empty allows any domain.")}
          {text("tenants", "Allowed tenant IDs (tid)", "Entra ID: comma separated tenant GUIDs.")}
        </div>

        <div className="grid gap-1">
          <Checkbox
            label="Enabled"
            checked={v.enabled}
            onChange={(e) => set("enabled", e.target.checked)}
          />
          <Checkbox
            label="Create accounts on first sign-in"
            checked={v.autoProvision}
            onChange={(e) => set("autoProvision", e.target.checked)}
          />
          <Checkbox
            label="Link to an existing account with the same verified email (never admins, managers or superusers)"
            checked={v.linkExisting}
            onChange={(e) => set("linkExisting", e.target.checked)}
          />
          <Checkbox
            label="Trust the provider's email even without email_verified (Entra ID)"
            checked={v.trustEmail}
            onChange={(e) => set("trustEmail", e.target.checked)}
          />
          {v.trustEmail && v.issuer.includes("{tenantid}") && (
            <p
              role="alert"
              className="flex items-start gap-2 rounded-control bg-warn-soft p-2 text-caption text-warn"
            >
              <ShieldAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
              Multi-tenant issuer with a trusted email: users in any allowed tenant (including
              guests) can set an unverified email address. Keep account linking off, or list only
              tenants you control.
            </p>
          )}
          <Checkbox
            label="Sign out of the provider too (RP-initiated logout)"
            checked={v.rpLogout}
            onChange={(e) => set("rpLogout", e.target.checked)}
          />
        </div>
      </div>
    </Dialog>
  );
}

function SsoOnlyPanel() {
  const settings = useQuery(ssoSettingsQuery);
  const confirm = useConfirm();
  const [emails, setEmails] = useState<string | null>(null);
  const save = useApiMutation(
    (body: { sso_only?: boolean; break_glass_emails?: string[] }) =>
      api<SsoSettings>("/admin/sso-providers/settings", { method: "PUT", body }),
    { success: "Saved.", invalidate: CHANGED, onSuccess: () => setEmails(null) },
  );
  if (settings.isPending) return <Skeleton className="h-24" />;
  if (settings.isError) return null;
  const s = settings.data;
  const emailText = emails ?? s.break_glass_emails.join(", ");
  const parsed = emailText
    .split(/[\s,;]+/)
    .map((e) => e.trim())
    .filter(Boolean);

  return (
    <Panel>
      <PanelHeader
        icon={<ShieldAlert />}
        title="SSO-only sign-in"
        description="Turn off password sign-in for everyone except break-glass accounts."
      />
      <div className="grid gap-4 p-4">
        {s.emergency_password_login && (
          <p className="rounded-control bg-warn-soft p-2 text-caption text-warn">
            SSO_EMERGENCY_PASSWORD_LOGIN is set on the server: password sign-in is open to everyone
            until it is removed.
          </p>
        )}
        <Switch
          checked={s.sso_only}
          label="Require single sign-on"
          description={
            s.sso_only && !s.sso_only_active
              ? "On, but inactive: no provider is enabled."
              : "Only applies while at least one provider is enabled."
          }
          disabled={save.isPending}
          onCheckedChange={async (on) => {
            if (on) {
              const ok = await confirm({
                title: "Require single sign-on?",
                body: "Everyone except the break-glass accounts below loses password sign-in. Test a provider sign-in in a private window first. If you get locked out, set SSO_EMERGENCY_PASSWORD_LOGIN=true on the gateway and restart it.",
                confirmLabel: "Require SSO",
                danger: true,
              });
              if (!ok) return;
            }
            save.mutate({ sso_only: on });
          }}
        />
        <Field
          label="Break-glass emails"
          hint="These users can always sign in with a password. Empty means every superuser."
        >
          {(p) => (
            <Input
              {...p}
              value={emailText}
              placeholder="root@example.com"
              onChange={(e) => setEmails(e.target.value)}
            />
          )}
        </Field>
        <div>
          <Button
            size="sm"
            disabled={emails === null}
            loading={save.isPending}
            onClick={() => save.mutate({ break_glass_emails: parsed })}
          >
            Save break-glass list
          </Button>
        </div>
      </div>
    </Panel>
  );
}
