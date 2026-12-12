import { useQuery } from "@tanstack/react-query";
import { Ban, CircleCheck, Plus, ShieldCheck, ShieldOff, Trash2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { grantColumns } from "./connected-apps-page";
import {
  clientsQuery,
  createClient,
  deleteClient,
  grantsQuery,
  type McpClient,
  type McpGrant,
  oauthKeys,
  patchClient,
  revokeGrant,
} from "./oauth-api";
import { clientKindLabel, parseRedirectUris } from "./oauth-logic";

/** Manager+: MCP OAuth clients (CIMD, pre-registered, DCR) and every user's grants. */
export function McpClientsPage() {
  const clients = useQuery(clientsQuery);
  const grants = useQuery(grantsQuery);
  const confirm = useConfirm();
  const [createOpen, setCreateOpen] = useState(0);
  const [issued, setIssued] = useState<McpClient | null>(null);

  const patch = useApiMutation(
    ({ c, body }: { c: McpClient; body: { trusted?: boolean; disabled?: boolean } }) =>
      patchClient(c.client_id, body),
    {
      success: (res) => `${res.name} updated`,
      invalidate: [oauthKeys.clients, oauthKeys.grants],
    },
  );
  const remove = useApiMutation((c: McpClient) => deleteClient(c.client_id), {
    success: (_r, c) => `${c.name} removed`,
    invalidate: [oauthKeys.clients, oauthKeys.grants],
  });
  const revoke = useApiMutation((g: McpGrant) => revokeGrant(g.id), {
    success: (_r, g) => `Revoked ${g.client_name} for ${g.user_email}`,
    invalidate: [oauthKeys.grants, oauthKeys.clients],
  });

  const onDelete = async (c: McpClient) => {
    if (
      await confirm({
        title: `Remove ${c.name}?`,
        body: "Every connection made with this client is revoked. A metadata-URL client can register again on its next sign-in; disable it to block it.",
        confirmLabel: "Remove client",
        danger: true,
      })
    ) {
      remove.mutate(c);
    }
  };
  const onRevoke = async (g: McpGrant) => {
    if (
      await confirm({
        title: `Revoke ${g.client_name} for ${g.user_email}?`,
        body: "Its tokens stop working within 30 seconds.",
        confirmLabel: "Revoke",
        danger: true,
      })
    ) {
      revoke.mutate(g);
    }
  };

  const columns: Column<McpClient>[] = [
    {
      id: "name",
      header: "Client",
      sortValue: (c) => c.name,
      cell: (c) => (
        <div className="grid gap-0.5">
          <span className="flex flex-wrap items-center gap-1.5 font-medium">
            {c.name}
            {c.trusted ? <Badge tone="ok">Trusted</Badge> : <Badge tone="warn">Unverified</Badge>}
            {c.disabled && <Badge tone="down">Disabled</Badge>}
          </span>
          <span className="readout break-all text-caption text-ink-muted">{c.client_id}</span>
        </div>
      ),
    },
    {
      id: "kind",
      header: "Registration",
      sortValue: (c) => c.kind,
      cell: (c) => (
        <span className="text-sm">
          {clientKindLabel(c.kind)}
          {c.confidential ? " (secret)" : ""}
        </span>
      ),
    },
    {
      id: "redirects",
      header: "Redirect URIs",
      cell: (c) => (
        <span className="readout line-clamp-2 break-all text-caption">
          {c.redirect_uris.join(", ")}
        </span>
      ),
    },
    {
      id: "grants",
      header: "Connections",
      sortValue: (c) => c.active_grants,
      cell: (c) => <span className="text-sm">{c.active_grants}</span>,
    },
    {
      id: "created",
      header: "Added",
      sortValue: (c) => c.created_at ?? "",
      cell: (c) => <span className="text-sm">{fmtAge(c.created_at)}</span>,
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (c) => (
        <RowActions
          actions={[
            c.trusted
              ? {
                  icon: ShieldOff,
                  label: `Mark ${c.name} unverified`,
                  onClick: () => patch.mutate({ c, body: { trusted: false } }),
                }
              : {
                  icon: ShieldCheck,
                  label: `Trust ${c.name}`,
                  tone: "accent",
                  onClick: () => patch.mutate({ c, body: { trusted: true } }),
                },
            c.disabled
              ? {
                  icon: CircleCheck,
                  label: `Enable ${c.name}`,
                  onClick: () => patch.mutate({ c, body: { disabled: false } }),
                }
              : {
                  icon: Ban,
                  label: `Disable ${c.name}`,
                  onClick: () => patch.mutate({ c, body: { disabled: true } }),
                },
            {
              icon: Trash2,
              label: `Remove ${c.name}`,
              tone: "danger",
              onClick: () => void onDelete(c),
            },
          ]}
        />
      ),
    },
  ];

  const info = clients.data;

  return (
    <Page>
      <PageHeader
        title="MCP clients"
        description="Apps that connect to /mcp with OAuth instead of an API key. Users approve each app on a consent page; tokens act for one user and one project."
        actions={
          <Button variant="primary" onClick={() => setCreateOpen((n) => n + 1)}>
            <Plus aria-hidden />
            Register client
          </Button>
        }
      />

      {info && !info.oauth_enabled && (
        <div
          role="status"
          className="rounded-panel border border-hairline bg-warn-soft px-4 py-3 text-sm text-ink"
        >
          OAuth for MCP is off. Set <code className="readout">MCP_PUBLIC_URL</code> to the gateway's
          public https address to turn it on; until then /mcp accepts API keys only.
        </div>
      )}

      <Panel>
        <PanelHeader
          title="Clients"
          description={
            info?.dcr_enabled
              ? "Metadata-URL (CIMD) clients register themselves on first use; dynamic registration is on."
              : "Metadata-URL (CIMD) clients register themselves on first use. Mark the ones you know as trusted."
          }
        />
        {clients.isError ? (
          <p className="p-4 text-sm text-ink">Couldn't load MCP clients.</p>
        ) : clients.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="MCP clients"
            rows={clients.data.clients}
            columns={columns}
            rowKey={(c) => c.client_id}
            searchText={(c) => `${c.name} ${c.client_id} ${c.domain}`}
            searchLabel="Filter clients"
            initialSort={{ id: "created", desc: true }}
            empty={
              <EmptyState title="No MCP clients yet">
                Clients appear when a user first connects one, or register one here for apps that
                cannot publish a metadata URL.
              </EmptyState>
            }
          />
        )}
      </Panel>

      <Panel>
        <PanelHeader title="Connections" description="Every user's approved apps." />
        {grants.isError ? (
          <p className="p-4 text-sm text-ink">Couldn't load connections.</p>
        ) : grants.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="MCP connections"
            rows={grants.data}
            columns={grantColumns({ onRevoke: (g) => void onRevoke(g), showUser: true })}
            rowKey={(g) => g.id}
            searchText={(g) => `${g.client_name} ${g.user_email} ${g.owner_name ?? ""}`}
            searchLabel="Filter connections"
            initialSort={{ id: "created", desc: true }}
            empty={
              <EmptyState title="No connections">No user has connected an app yet.</EmptyState>
            }
          />
        )}
      </Panel>

      <CreateClientDialog
        key={`create-${createOpen}`}
        open={createOpen > 0 && issued === null}
        onClose={() => setCreateOpen(0)}
        onCreated={(c) => {
          setCreateOpen(0);
          setIssued(c);
        }}
      />
      <Dialog
        open={issued !== null}
        onOpenChange={(o) => !o && setIssued(null)}
        title="Client registered"
        description={
          issued?.client_secret
            ? "Copy the client secret now. It is not shown again; only its hash is stored."
            : "A public client: it proves itself with PKCE, no secret."
        }
        footer={
          <Button variant="primary" onClick={() => setIssued(null)}>
            Done
          </Button>
        }
      >
        {issued && (
          <div className="grid gap-3 text-sm">
            <div className="grid gap-1">
              <span className="text-ink-muted">Client ID</span>
              <span className="flex items-center gap-2">
                <code className="readout break-all">{issued.client_id}</code>
                <CopyButton value={issued.client_id} label="Copy client ID" />
              </span>
            </div>
            {issued.client_secret && (
              <div className="grid gap-1">
                <span className="text-ink-muted">Client secret</span>
                <span className="flex items-center gap-2">
                  <code className="readout break-all">{issued.client_secret}</code>
                  <CopyButton value={issued.client_secret} label="Copy client secret" />
                </span>
              </div>
            )}
          </div>
        )}
      </Dialog>
    </Page>
  );
}

function CreateClientDialog({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: (c: McpClient) => void;
}) {
  const [name, setName] = useState("");
  const [uris, setUris] = useState("");
  const [confidential, setConfidential] = useState(false);
  const [errors, setErrors] = useState<{ name?: string; uris?: string }>({});
  const save = useApiMutation(
    (body: { name: string; redirect_uris: string[]; confidential: boolean }) => createClient(body),
    { invalidate: [oauthKeys.clients], onSuccess: (res) => onCreated(res) },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const parsed = parseRedirectUris(uris);
    const found: { name?: string; uris?: string } = {};
    if (!name.trim()) found.name = "Name the client";
    if (parsed.error) found.uris = parsed.error;
    setErrors(found);
    if (Object.keys(found).length === 0) {
      save.mutate({ name: name.trim(), redirect_uris: parsed.uris, confidential });
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => !o && onClose()}
      title="Register an MCP client"
      description="For apps that cannot publish a client metadata URL. Redirect URIs must match exactly (any port on 127.0.0.1/localhost)."
      footer={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" type="submit" form="mcp-client-form" loading={save.isPending}>
            Register
          </Button>
        </>
      }
    >
      <form id="mcp-client-form" onSubmit={submit} noValidate className="grid gap-4">
        <Field label="Name" error={errors.name} hint="Shown to users on the consent page.">
          {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
        </Field>
        <Field label="Redirect URIs" error={errors.uris} hint="One per line.">
          {(p) => (
            <Textarea
              {...p}
              className="readout"
              rows={3}
              value={uris}
              placeholder="http://127.0.0.1/callback"
              onChange={(e) => setUris(e.target.value)}
            />
          )}
        </Field>
        <Switch
          checked={confidential}
          onCheckedChange={setConfidential}
          label="Confidential client"
          description="Issue a client secret (server-side apps only; desktop and CLI apps are public)."
        />
      </form>
    </Dialog>
  );
}
