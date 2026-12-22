import { queryOptions, useQuery } from "@tanstack/react-query";
import { Pencil, Plus, ShieldAlert, ShieldCheck, Trash2, UserCog, X } from "lucide-react";
import { type ChangeEvent, useState } from "react";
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
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { fmtAge, parseUtc } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { SSO_ROLES, type SsoRoleMapping } from "./logic";

export interface SamlProvider {
  provider_id: string;
  label: string;
  enabled: boolean;
  idp_entity_id: string;
  idp_sso_url: string;
  idp_x509_cert: string;
  sp_entity_id: string | null;
  sp_entity_id_effective: string;
  acs_url: string;
  metadata_url: string;
  email_attr: string;
  groups_attr: string | null;
  role_mappings: SsoRoleMapping[];
  default_role: string;
  require_group_match: boolean;
  auto_provision: boolean;
  link_existing: boolean;
  allowed_domains: string[];
  want_assertions_signed: boolean;
  clock_skew_s: number;
  allow_sha1: boolean;
  trust_email: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface ScimToken {
  id: string;
  label: string;
  created_by: string | null;
  created_at: string | null;
  last_used_at: string | null;
  enabled: boolean;
}

interface ScimTokenCreated extends ScimToken {
  token: string;
}

interface SamlForm {
  provider_id: string;
  label: string;
  enabled: boolean;
  idp_entity_id: string;
  idp_sso_url: string;
  idp_x509_cert: string;
  sp_entity_id: string;
  email_attr: string;
  groups_attr: string;
  role_mappings: SsoRoleMapping[];
  default_role: string;
  require_group_match: boolean;
  auto_provision: boolean;
  link_existing: boolean;
  allowed_domains: string;
  want_assertions_signed: boolean;
  clock_skew_s: string;
  allow_sha1: boolean;
  trust_email: boolean;
}

const EMPTY_SAML: SamlForm = {
  provider_id: "",
  label: "",
  enabled: true,
  idp_entity_id: "",
  idp_sso_url: "",
  idp_x509_cert: "",
  sp_entity_id: "",
  email_attr: "email",
  groups_attr: "groups",
  role_mappings: [],
  default_role: "VIEWER",
  require_group_match: false,
  auto_provision: false,
  link_existing: false,
  allowed_domains: "",
  want_assertions_signed: true,
  clock_skew_s: "60",
  allow_sha1: false,
  trust_email: false,
};

const SAML_SLUG = /^[a-z0-9][a-z0-9-]{0,57}$/;

const samlKeys = {
  providers: ["sso", "saml-providers"] as const,
};

const scimKeys = {
  tokens: ["sso", "scim-tokens"] as const,
};

const samlProvidersQuery = queryOptions({
  queryKey: samlKeys.providers,
  queryFn: () => api<SamlProvider[]>("/admin/sso-providers/saml"),
});

const scimTokensQuery = queryOptions({
  queryKey: scimKeys.tokens,
  queryFn: () => api<ScimToken[]>("/admin/sso-providers/scim/tokens"),
});

const splitDomains = (v: string) =>
  v
    .split(/[\s,]+/)
    .map((s) => s.trim().toLowerCase().replace(/^@/, ""))
    .filter(Boolean);

function samlFormFrom(p: SamlProvider): SamlForm {
  return {
    provider_id: p.provider_id,
    label: p.label,
    enabled: p.enabled,
    idp_entity_id: p.idp_entity_id,
    idp_sso_url: p.idp_sso_url,
    idp_x509_cert: p.idp_x509_cert,
    sp_entity_id: p.sp_entity_id ?? "",
    email_attr: p.email_attr || "email",
    groups_attr: p.groups_attr ?? "",
    role_mappings: (p.role_mappings ?? []).map((m) => ({ ...m })),
    default_role: p.default_role || "VIEWER",
    require_group_match: p.require_group_match,
    auto_provision: p.auto_provision,
    link_existing: p.link_existing,
    allowed_domains: (p.allowed_domains ?? []).join(", "),
    want_assertions_signed: p.want_assertions_signed,
    clock_skew_s: String(p.clock_skew_s ?? 60),
    allow_sha1: p.allow_sha1,
    trust_email: p.trust_email,
  };
}

function validateSaml(
  v: SamlForm,
  mode: "create" | "edit",
): Partial<Record<keyof SamlForm, string>> {
  const e: Partial<Record<keyof SamlForm, string>> = {};
  if (mode === "create" && !SAML_SLUG.test(v.provider_id.trim())) {
    e.provider_id = "Use lowercase letters, digits and dashes (max 58 characters).";
  }
  if (!v.label.trim()) e.label = "Name the button users will see.";
  if (!v.idp_entity_id.trim()) e.idp_entity_id = "Enter the IdP entity ID.";
  if (!/^https?:\/\/\S+$/.test(v.idp_sso_url.trim())) {
    e.idp_sso_url = "Enter the IdP SSO URL (https://…).";
  }
  if (!v.idp_x509_cert.trim()) {
    e.idp_x509_cert = "Paste the IdP X.509 signing certificate in PEM format.";
  }
  const skew = Number(v.clock_skew_s);
  if (!Number.isInteger(skew) || skew < 0 || skew > 300) {
    e.clock_skew_s = "Enter a whole number from 0 to 300.";
  }
  if (v.auto_provision && splitDomains(v.allowed_domains).length === 0) {
    e.allowed_domains = "Auto-provisioning needs at least one allowed email domain.";
  }
  if (v.role_mappings.some((m) => !m.group.trim())) {
    e.role_mappings = "Every mapping row needs a group.";
  }
  return e;
}

function toSamlPayload(v: SamlForm, mode: "create" | "edit") {
  const body: Record<string, unknown> = {
    label: v.label.trim(),
    enabled: v.enabled,
    idp_entity_id: v.idp_entity_id.trim(),
    idp_sso_url: v.idp_sso_url.trim(),
    idp_x509_cert: v.idp_x509_cert.trim(),
    sp_entity_id: v.sp_entity_id.trim() || null,
    email_attr: v.email_attr.trim() || "email",
    groups_attr: v.groups_attr.trim() || null,
    role_mappings: v.role_mappings.map((m) => ({ group: m.group.trim(), role: m.role })),
    default_role: v.default_role,
    require_group_match: v.require_group_match,
    auto_provision: v.auto_provision,
    link_existing: v.link_existing,
    allowed_domains: splitDomains(v.allowed_domains),
    want_assertions_signed: v.want_assertions_signed,
    clock_skew_s: Number(v.clock_skew_s),
    allow_sha1: v.allow_sha1,
    trust_email: v.trust_email,
  };
  if (mode === "create") body.provider_id = v.provider_id.trim();
  return body;
}

function samlLoginUrl(p: SamlProvider): string {
  if (p.metadata_url.endsWith("/metadata")) {
    return `${p.metadata_url.slice(0, -"/metadata".length)}/login`;
  }
  return `${window.location.origin}/auth/sso/saml/${encodeURIComponent(p.provider_id)}/login`;
}

function CopyableEndpoint({
  label,
  value,
  copyLabel,
}: {
  label: string;
  value: string;
  copyLabel: string;
}) {
  return (
    <div className="flex items-center gap-2 rounded-control bg-inset px-2 py-1">
      <span className="w-24 shrink-0 text-caption text-ink-muted">{label}</span>
      <code className="min-w-0 flex-1 truncate text-caption text-ink">{value}</code>
      <CopyButton value={value} label={copyLabel} />
    </div>
  );
}

export function SamlProvidersPanel() {
  const providers = useQuery(samlProvidersQuery);
  const confirm = useConfirm();
  const [editing, setEditing] = useState<SamlProvider | "new" | null>(null);

  const remove = useApiMutation(
    (providerId: string) =>
      api(`/admin/sso-providers/saml/${encodeURIComponent(providerId)}`, { method: "DELETE" }),
    {
      success: "SAML provider deleted.",
      invalidate: [samlKeys.providers, ["ui-context"]],
    },
  );

  return (
    <Panel>
      <PanelHeader
        icon={<ShieldCheck />}
        title="SAML 2.0 providers"
        description="Configure SAML 2.0 Service Provider connections for enterprise identity providers."
        actions={
          <Button size="sm" variant="primary" onClick={() => setEditing("new")}>
            <Plus aria-hidden /> Add SAML provider
          </Button>
        }
      />
      {providers.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : providers.isError ? (
        <p className="p-4 text-sm text-down">
          Couldn't load SAML providers. {providers.error.message}
        </p>
      ) : providers.data.length === 0 ? (
        <EmptyState title="No SAML 2.0 provider yet">
          Add an IdP entity ID, SSO URL, and X.509 signing certificate to generate your SP Metadata
          and ACS URLs.
        </EmptyState>
      ) : (
        <ul className="divide-y divide-hairline">
          {providers.data.map((p) => (
            <li key={p.provider_id} className="grid gap-2 px-4 py-3">
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <p className="flex items-center gap-2 text-sm font-medium text-ink">
                    {p.label}
                    <Badge tone={p.enabled ? "ok" : "neutral"}>
                      {p.enabled ? "Enabled" : "Disabled"}
                    </Badge>
                  </p>
                  <p className="truncate text-caption text-ink-muted">
                    {p.provider_id} · {p.idp_entity_id}
                  </p>
                </div>
                <RowActions
                  actions={[
                    { icon: Pencil, label: "Edit", onClick: () => setEditing(p) },
                    {
                      icon: Trash2,
                      label: "Delete",
                      tone: "danger",
                      onClick: async () => {
                        const ok = await confirm({
                          title: `Delete ${p.label}?`,
                          body: "Users linked to this SAML provider keep their accounts but lose this sign-in method.",
                          confirmLabel: "Delete",
                          danger: true,
                        });
                        if (ok) remove.mutate(p.provider_id);
                      },
                    },
                  ]}
                />
              </div>
              <div className="grid gap-1">
                <CopyableEndpoint
                  label="Metadata URL"
                  value={p.metadata_url}
                  copyLabel="Copy metadata URL"
                />
                <CopyableEndpoint label="ACS URL" value={p.acs_url} copyLabel="Copy ACS URL" />
                <CopyableEndpoint
                  label="Login URL"
                  value={samlLoginUrl(p)}
                  copyLabel="Copy login URL"
                />
              </div>
            </li>
          ))}
        </ul>
      )}
      {editing && (
        <SamlProviderDialog
          provider={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </Panel>
  );
}

function SamlProviderDialog({
  provider,
  onClose,
}: {
  provider: SamlProvider | null;
  onClose: () => void;
}) {
  const mode = provider ? "edit" : "create";
  const [v, setV] = useState<SamlForm>(() => (provider ? samlFormFrom(provider) : EMPTY_SAML));
  const [errors, setErrors] = useState<Partial<Record<keyof SamlForm, string>>>({});
  const set = <K extends keyof SamlForm>(k: K, val: SamlForm[K]) =>
    setV((s) => ({ ...s, [k]: val }));

  const save = useApiMutation(
    () =>
      provider
        ? api<SamlProvider>(
            `/admin/sso-providers/saml/${encodeURIComponent(provider.provider_id)}`,
            {
              method: "PUT",
              body: toSamlPayload(v, "edit"),
            },
          )
        : api<SamlProvider>("/admin/sso-providers/saml", {
            method: "POST",
            body: toSamlPayload(v, "create"),
          }),
    {
      success: provider ? "SAML provider saved." : "SAML provider added.",
      invalidate: [samlKeys.providers, ["ui-context"]],
      onSuccess: onClose,
    },
  );

  const submit = () => {
    const e = validateSaml(v, mode);
    setErrors(e);
    if (Object.keys(e).length === 0) save.mutate(undefined);
  };

  const text = (
    k: keyof SamlForm,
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
      title={provider ? `Edit ${provider.label}` : "Add SAML 2.0 provider"}
      description="Register the gateway's SP Metadata and ACS URL at your identity provider after saving."
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" loading={save.isPending} onClick={submit}>
            {provider ? "Save" : "Add SAML provider"}
          </Button>
        </>
      }
    >
      <div className="grid gap-4">
        <Switch
          checked={v.enabled}
          onCheckedChange={(on) => set("enabled", on)}
          label="Enabled"
          description="Allow users to sign in with this SAML provider."
        />

        <div className="grid gap-4 sm:grid-cols-2">
          {mode === "create"
            ? text("provider_id", "Provider ID", "Used in metadata and ACS URLs. Cannot change.", {
                placeholder: "okta-saml",
              })
            : null}
          {text("label", "Button label", undefined, { placeholder: "Corporate SAML" })}
        </div>

        {provider && (
          <div className="grid gap-1">
            <CopyableEndpoint
              label="Metadata URL"
              value={provider.metadata_url}
              copyLabel="Copy metadata URL"
            />
            <CopyableEndpoint label="ACS URL" value={provider.acs_url} copyLabel="Copy ACS URL" />
            <CopyableEndpoint
              label="Login URL"
              value={samlLoginUrl(provider)}
              copyLabel="Copy login URL"
            />
          </div>
        )}

        {text(
          "idp_entity_id",
          "IdP entity ID",
          "Issuer URI from your identity provider metadata.",
          {
            placeholder: "https://idp.example.com/entity",
          },
        )}
        {text("idp_sso_url", "IdP SSO URL", "HTTP-Redirect SingleSignOnService endpoint URL.", {
          placeholder: "https://idp.example.com/sso/saml",
        })}
        {text(
          "sp_entity_id",
          "SP entity ID (optional)",
          "Leave blank to default to the Metadata URL.",
          { placeholder: provider?.sp_entity_id_effective ?? "https://gateway.example.com/…" },
        )}

        <Field
          label="IdP X.509 certificate (PEM)"
          hint="Paste the base64 PEM certificate block used by your IdP to sign assertions."
          error={errors.idp_x509_cert}
        >
          {(p) => (
            <textarea
              {...p}
              rows={5}
              spellCheck={false}
              placeholder={"-----BEGIN CERTIFICATE-----\n…\n-----END CERTIFICATE-----"}
              value={v.idp_x509_cert}
              onChange={(e: ChangeEvent<HTMLTextAreaElement>) =>
                set("idp_x509_cert", e.target.value)
              }
              className={cn(
                "min-h-28 w-full rounded-control border border-hairline bg-inset px-3 py-2 font-mono text-xs text-ink placeholder:text-ink-faint",
                "transition-colors focus-visible:border-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30",
                "aria-invalid:border-down disabled:opacity-50",
              )}
            />
          )}
        </Field>

        <div className="grid gap-4 sm:grid-cols-3">
          {text("email_attr", "Email attribute", "SAML attribute containing the user email.")}
          {text("groups_attr", "Groups attribute", "Leave empty if your IdP sends no groups.")}
          {text("clock_skew_s", "Clock skew (s)", "Allowed drift, 0 to 300 seconds.", {
            type: "number",
          })}
        </div>

        <fieldset className="grid gap-2">
          <legend className="text-sm font-medium text-ink">Role mapping</legend>
          <p className="text-caption text-ink-muted">
            Users receive the highest role matched by their SAML groups. The last active admin is
            never demoted.
          </p>
          {v.role_mappings.map((m, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: editable rows without stable ids
            <div key={i} className="flex items-center gap-2">
              <Input
                aria-label={`SAML group ${i + 1}`}
                placeholder="gateway-admins"
                value={m.group}
                onChange={(e) =>
                  set(
                    "role_mappings",
                    v.role_mappings.map((x, j) => (j === i ? { ...x, group: e.target.value } : x)),
                  )
                }
              />
              <Select
                aria-label={`Role for SAML group ${i + 1}`}
                className="w-40"
                value={m.role}
                onChange={(e) =>
                  set(
                    "role_mappings",
                    v.role_mappings.map((x, j) => (j === i ? { ...x, role: e.target.value } : x)),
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
                aria-label={`Remove SAML mapping ${i + 1}`}
                onClick={() =>
                  set(
                    "role_mappings",
                    v.role_mappings.filter((_, j) => j !== i),
                  )
                }
              >
                <X aria-hidden />
              </Button>
            </div>
          ))}
          {errors.role_mappings && <p className="text-caption text-down">{errors.role_mappings}</p>}
          <div className="flex flex-wrap items-end gap-4">
            <Button
              size="sm"
              onClick={() =>
                set("role_mappings", [...v.role_mappings, { group: "", role: "VIEWER" }])
              }
            >
              <Plus aria-hidden /> Add mapping
            </Button>
            <Field label="Default role (no group matched)">
              {(p) => (
                <Select
                  {...p}
                  className="w-40"
                  value={v.default_role}
                  onChange={(e) => set("default_role", e.target.value)}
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
            checked={v.require_group_match}
            onChange={(e) => set("require_group_match", e.target.checked)}
          />
        </fieldset>

        {text(
          "allowed_domains",
          "Allowed email domains",
          "Comma separated. Required when auto-provisioning is enabled.",
          { placeholder: "example.com" },
        )}

        <div className="grid gap-1">
          <Checkbox
            label="Create accounts on first sign-in (auto-provision)"
            checked={v.auto_provision}
            onChange={(e) => set("auto_provision", e.target.checked)}
          />
          <Checkbox
            label="Link to an existing account with the same verified email"
            checked={v.link_existing}
            onChange={(e) => set("link_existing", e.target.checked)}
          />
          <Checkbox
            label="Require signed SAML assertions"
            checked={v.want_assertions_signed}
            onChange={(e) => set("want_assertions_signed", e.target.checked)}
          />
          <Checkbox
            label="Trust IdP email without assertion verification"
            checked={v.trust_email}
            onChange={(e) => set("trust_email", e.target.checked)}
          />
          <Checkbox
            label="Allow legacy SHA-1 XML signatures (not recommended)"
            checked={v.allow_sha1}
            onChange={(e) => set("allow_sha1", e.target.checked)}
          />
        </div>
      </div>
    </Dialog>
  );
}

export function ScimTokensPanel() {
  const tokens = useQuery(scimTokensQuery);
  const confirm = useConfirm();
  const [creating, setCreating] = useState(false);

  const scimBaseUrl = `${window.location.origin}/scim/v2`;

  const revoke = useApiMutation(
    (tokenId: string) =>
      api(`/admin/sso-providers/scim/tokens/${encodeURIComponent(tokenId)}`, {
        method: "DELETE",
      }),
    { success: "SCIM token revoked.", invalidate: [scimKeys.tokens] },
  );

  return (
    <Panel>
      <PanelHeader
        icon={<UserCog />}
        title="SCIM 2.0 provisioning"
        description="Issue bearer tokens for automated user provisioning and deprovisioning from your identity provider."
        actions={
          <Button size="sm" variant="primary" onClick={() => setCreating(true)}>
            <Plus aria-hidden /> Create token
          </Button>
        }
      />
      <div className="border-b border-hairline px-4 py-3">
        <CopyableEndpoint
          label="SCIM base URL"
          value={scimBaseUrl}
          copyLabel="Copy SCIM base URL"
        />
      </div>
      {tokens.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : tokens.isError ? (
        <p className="p-4 text-sm text-down">Couldn't load SCIM tokens. {tokens.error.message}</p>
      ) : tokens.data.length === 0 ? (
        <EmptyState title="No SCIM bearer tokens yet">
          Create a token and configure your IdP SCIM client with the base URL above.
        </EmptyState>
      ) : (
        <ul className="divide-y divide-hairline">
          {tokens.data.map((t) => (
            <li key={t.id} className="flex items-center justify-between gap-3 px-4 py-3">
              <div className="min-w-0">
                <p className="flex items-center gap-2 text-sm font-medium text-ink">
                  {t.label}
                  <Badge tone={t.enabled ? "ok" : "neutral"}>
                    {t.enabled ? "Enabled" : "Disabled"}
                  </Badge>
                </p>
                <p className="truncate text-caption text-ink-muted">
                  Created by {t.created_by || "—"} · Created{" "}
                  <span title={parseUtc(t.created_at)?.toISOString() ?? undefined}>
                    {fmtAge(t.created_at)}
                  </span>{" "}
                  · Last used{" "}
                  <span title={parseUtc(t.last_used_at)?.toISOString() ?? undefined}>
                    {t.last_used_at ? fmtAge(t.last_used_at) : "never"}
                  </span>
                </p>
              </div>
              <RowActions
                actions={[
                  {
                    icon: Trash2,
                    label: "Revoke",
                    tone: "danger",
                    onClick: async () => {
                      const ok = await confirm({
                        title: `Revoke "${t.label}"?`,
                        body: "Any identity provider using this bearer token will immediately stop syncing users.",
                        confirmLabel: "Revoke",
                        danger: true,
                      });
                      if (ok) revoke.mutate(t.id);
                    },
                  },
                ]}
              />
            </li>
          ))}
        </ul>
      )}
      {creating && <CreateScimTokenDialog onClose={() => setCreating(false)} />}
    </Panel>
  );
}

function CreateScimTokenDialog({ onClose }: { onClose: () => void }) {
  const [label, setLabel] = useState("");
  const [error, setError] = useState<string | undefined>();
  const [created, setCreated] = useState<ScimTokenCreated | null>(null);

  const create = useApiMutation(
    (tokenLabel: string) =>
      api<ScimTokenCreated>("/admin/sso-providers/scim/tokens", {
        method: "POST",
        body: { label: tokenLabel },
      }),
    {
      success: "SCIM token created.",
      invalidate: [scimKeys.tokens],
      onSuccess: (res) => setCreated(res),
    },
  );

  const submit = () => {
    const trimmed = label.trim();
    if (!trimmed) {
      setError("Enter a label to identify this token.");
      return;
    }
    setError(undefined);
    create.mutate(trimmed);
  };

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      size="sm"
      title={created ? "Copy your SCIM bearer token" : "Create SCIM bearer token"}
      description={
        created
          ? `Token "${created.label}" is active and ready to use.`
          : "Name the identity provider or integration that will use this token."
      }
      footer={
        created ? (
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        ) : (
          <>
            <Button variant="ghost" onClick={onClose}>
              Cancel
            </Button>
            <Button variant="primary" loading={create.isPending} onClick={submit}>
              Create token
            </Button>
          </>
        )
      }
    >
      {created ? (
        <div className="grid gap-3">
          <p
            role="alert"
            className="flex items-start gap-2 rounded-control bg-warn-soft p-2.5 text-caption text-warn"
          >
            <ShieldAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            Copy this bearer token now. It is only shown once and cannot be retrieved after you
            close this dialog.
          </p>
          <div className="flex items-center gap-2 rounded-control border border-hairline bg-inset px-2.5 py-2">
            <code className="min-w-0 flex-1 break-all font-mono text-xs text-ink">
              {created.token}
            </code>
            <CopyButton value={created.token} label="Copy token" />
          </div>
        </div>
      ) : (
        <Field label="Label" hint="For example: Okta production SCIM" error={error}>
          {(p) => (
            <Input
              {...p}
              maxLength={120}
              placeholder="Okta SCIM"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              autoComplete="off"
            />
          )}
        </Field>
      )}
    </Dialog>
  );
}
