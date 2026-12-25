import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import {
  Bot,
  Check,
  Gauge,
  KeyRound,
  Layers,
  Pencil,
  Plug,
  Plus,
  ShieldCheck,
  ShieldOff,
  Trash2,
  X,
} from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { StatusBadge } from "@/components/ui/status";
import { serversQuery } from "@/features/mcp/api";
import { PermissionsDialog as McpPermissionsDialog } from "@/features/mcp/permissions-dialog";
import { atLeast, hasCap, type UIContext, useUIContext } from "@/features/session/api";
import { tierLabel } from "@/features/settings/logic";
import { useApiMutation } from "@/lib/mutation";
import {
  allPermissionRequestsQuery,
  approvePermissionRequest,
  deleteProject,
  type IssuedKey,
  type Owner,
  ownersQuery,
  type PermissionRequest,
  type PermissionRequestStatus,
  rejectPermissionRequest,
  revokePermissionRequest,
  userEmailsQuery,
} from "./api";
import { ClientAgentsDialog } from "./client-agents-dialog";
import { ContextConfigDialog } from "./context-config-dialog";
import { KeyRevealDialog, KeysDialog } from "./keys-dialog";
import { PermissionsDialog } from "./permissions-dialog";
import { ProjectFormDialog } from "./project-form";
import { initials, ownerLinkLabel, TYPE_LABEL } from "./projects-logic";
import { SnippetsDialog } from "./snippets-dialog";
import { ThrottleConfigDialog } from "./throttle-config-dialog";

type Dialogs =
  | { kind: "none" }
  | { kind: "form"; owner: Owner | "new" }
  | { kind: "keys"; owner: Owner }
  | { kind: "perms"; owner: Owner }
  | { kind: "agents"; owner: Owner }
  | { kind: "context"; owner: Owner }
  | { kind: "throttle"; owner: Owner }
  | { kind: "mcp"; owner: Owner };

export function ProjectsPage() {
  const ctx = useUIContext();
  if (!hasCap(ctx, "projects")) return <LockedProjects ctx={ctx} />;
  return <ProjectsList ctx={ctx} />;
}

function LockedProjects({ ctx }: { ctx: UIContext }) {
  return (
    <Page>
      <PageHeader title="Projects & keys" description="Projects, API keys and model permissions." />
      <Panel>
        <EmptyState
          icon={<ShieldCheck aria-hidden />}
          title="Projects are not in your plan"
          action={
            <a
              href="/settings?tab=license"
              className="inline-flex h-9 items-center rounded-control bg-accent px-4 text-sm font-medium text-accent-ink hover:bg-accent-hover"
            >
              View plans
            </a>
          }
        >
          Your plan is <span className="readout">{ctx.tier}</span>. The projects feature unlocks
          project, key and permission management. Upgrade under Settings, License.
        </EmptyState>
      </Panel>
    </Page>
  );
}

function ProjectsList({ ctx }: { ctx: UIContext }) {
  const confirm = useConfirm();
  const isManager = atLeast(ctx, "manager");
  const isAdmin = atLeast(ctx, "admin");
  const owners = useQuery(ownersQuery);
  const users = useQuery({ ...userEmailsQuery, enabled: isManager });
  const [dialogs, setDialogs] = useState<Dialogs>({ kind: "none" });
  const mcpServers = useQuery({ ...serversQuery, enabled: isManager && dialogs.kind === "mcp" });
  const [issued, setIssued] = useState<IssuedKey | null>(null);
  const [snippets, setSnippets] = useState<{ open: boolean; key: string }>({
    open: false,
    key: "",
  });
  const [typeFilter, setTypeFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");

  const filteredOwners = useMemo(
    () =>
      owners.data?.filter((o) => {
        if (typeFilter && o.type !== typeFilter) return false;
        if (statusFilter === "active" && !o.is_active) return false;
        if (statusFilter === "inactive" && o.is_active) return false;
        return true;
      }),
    [owners.data, typeFilter, statusFilter],
  );

  const emailById = new Map((users.data ?? []).map((u) => [u.id, u.email]));
  const remove = useApiMutation((id: string) => deleteProject(id), {
    success: (_r, id) => `Deleted project ${id}.`,
    invalidate: [ownersQuery.queryKey, ["ui-context"]],
  });

  async function onDelete(o: Owner) {
    const ok = await confirm({
      title: `Delete project ${o.name}?`,
      body: "Its API keys and permissions are removed with it, and clients using them stop working.",
      confirmLabel: "Delete project",
      danger: true,
    });
    if (ok) remove.mutate(o.id);
  }

  const columns: Column<Owner>[] = [
    {
      id: "project",
      header: "Project",
      sortValue: (o) => o.name.toLowerCase(),
      cell: (o) => {
        const link = ownerLinkLabel(o, ctx.user?.id, emailById);
        return (
          <div className="flex min-w-0 items-center gap-3">
            <span className="grid size-8 shrink-0 place-items-center rounded-control bg-inset text-caption font-bold text-ink-muted">
              {initials(o.name)}
            </span>
            <div className="min-w-0">
              <p className="truncate font-medium text-ink">{o.name}</p>
              <p className="readout truncate text-caption text-ink-faint">{o.id}</p>
              {link && <p className="truncate text-micro text-ink-muted">{link}</p>}
            </div>
          </div>
        );
      },
    },
    {
      id: "type",
      header: "Type",
      sortValue: (o) => o.type,
      cell: (o) => <Badge>{TYPE_LABEL[o.type]}</Badge>,
      className: "hidden md:table-cell",
    },
    {
      id: "description",
      header: "Description",
      sortValue: (o) => o.description ?? "",
      cell: (o) =>
        o.description ? (
          <span className="line-clamp-2 text-caption text-ink-muted">{o.description}</span>
        ) : (
          <span className="text-caption text-ink-faint">No description</span>
        ),
      className: "hidden lg:table-cell",
    },
    {
      id: "access",
      header: "Access",
      sortValue: (o) => (o.is_active ? 2 : 0) + (o.block_endpoints ? 1 : 0),
      cell: (o) => (
        <div className="flex flex-wrap gap-1.5">
          <StatusBadge
            health={o.block_endpoints ? "ok" : "warn"}
            label={o.block_endpoints ? "Hardened" : "Unrestricted"}
          />
          <StatusBadge
            health={o.is_active ? "ok" : "idle"}
            label={o.is_active ? "Active" : "Inactive"}
          />
        </div>
      ),
    },
    {
      id: "ops",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (o) => (
        <RowActions
          actions={[
            {
              icon: KeyRound,
              label: `Keys for ${o.name}`,
              onClick: () => setDialogs({ kind: "keys", owner: o }),
            },
            {
              icon: ShieldCheck,
              label: `Permissions for ${o.name}`,
              onClick: () => setDialogs({ kind: "perms", owner: o }),
            },
            {
              icon: Plug,
              label: `MCP access for ${o.name}`,
              hidden: !isManager,
              onClick: () => setDialogs({ kind: "mcp", owner: o }),
            },
            {
              icon: Bot,
              label: `Client agents for ${o.name}`,
              hidden: !isAdmin,
              onClick: () => setDialogs({ kind: "agents", owner: o }),
            },
            {
              icon: Layers,
              label: `Context settings for ${o.name}`,
              hidden: !isManager,
              onClick: () => setDialogs({ kind: "context", owner: o }),
            },
            {
              icon: Gauge,
              label: `Throttling for ${o.name}`,
              hidden: !isManager,
              onClick: () => setDialogs({ kind: "throttle", owner: o }),
            },
            {
              icon: Pencil,
              label: `Edit ${o.name}`,
              hidden: !isManager,
              onClick: () => setDialogs({ kind: "form", owner: o }),
            },
            {
              icon: Trash2,
              label: `Delete ${o.name}`,
              tone: "danger",
              hidden: !isManager,
              onClick: () => void onDelete(o),
            },
          ]}
        />
      ),
    },
  ];

  const maxProjects = ctx.limits?.max_projects ?? null;
  const usedProjects = owners.data
    ? owners.data.filter((o) => o.is_active).length
    : (ctx.usage?.projects ?? 0);
  const atProjectLimit = maxProjects !== null && usedProjects >= maxProjects;

  return (
    <Page>
      <PageHeader
        title="Projects & keys"
        description={
          maxProjects !== null ? (
            <span>
              Projects hold API keys, model permissions and access settings ·{" "}
              <span className="readout">
                {usedProjects} of {maxProjects}
              </span>{" "}
              projects ({tierLabel(ctx.tier)})
              {atProjectLimit && (
                <>
                  {" "}
                  ·{" "}
                  <Link
                    to="/settings"
                    search={{ tab: "license" }}
                    className="font-medium text-accent-fg underline"
                  >
                    Upgrade
                  </Link>
                </>
              )}
            </span>
          ) : (
            "Projects hold API keys, model permissions and access settings."
          )
        }
        actions={
          isManager && (
            <Button
              variant="primary"
              disabled={atProjectLimit}
              title={
                atProjectLimit
                  ? `Project limit reached (${maxProjects} on ${tierLabel(ctx.tier)}). Upgrade from Settings › License.`
                  : undefined
              }
              onClick={() => setDialogs({ kind: "form", owner: "new" })}
            >
              <Plus aria-hidden /> New project
            </Button>
          )
        }
      />
      <Panel>
        <PanelHeader
          title="Projects"
          description={isAdmin ? "All projects on this gateway." : "Projects you can manage."}
        />
        <DataTable
          caption="Projects"
          rows={filteredOwners}
          loading={owners.isPending}
          rowKey={(o) => o.id}
          columns={columns}
          searchText={(o) => `${o.name} ${o.id} ${o.description ?? ""}`}
          searchLabel="Filter projects"
          toolbar={
            <>
              <Select
                aria-label="Filter by project type"
                className="h-8 w-auto text-xs"
                value={typeFilter}
                onChange={(e) => setTypeFilter(e.target.value)}
              >
                <option value="">All types</option>
                <option value="user">Personal</option>
                <option value="project">Team</option>
              </Select>
              <Select
                aria-label="Filter by project status"
                className="h-8 w-auto text-xs"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                <option value="">All statuses</option>
                <option value="active">Active</option>
                <option value="inactive">Inactive</option>
              </Select>
            </>
          }
          initialSort={{ id: "project" }}
          empty={
            typeFilter || statusFilter ? (
              "No projects match the selected filters."
            ) : (
              <EmptyState
                title="No projects yet"
                action={
                  isManager ? (
                    <Button
                      variant="primary"
                      onClick={() => setDialogs({ kind: "form", owner: "new" })}
                    >
                      <Plus aria-hidden /> New project
                    </Button>
                  ) : undefined
                }
              >
                {isManager
                  ? "Create a project, then issue an API key for it."
                  : "Ask a manager to create a project for you."}
              </EmptyState>
            )
          }
        />
      </Panel>

      {isAdmin && <PermissionApprovalQueue />}

      <ProjectFormDialog
        owner={dialogs.kind === "form" ? dialogs.owner : null}
        onClose={() => setDialogs({ kind: "none" })}
      />
      <KeysDialog
        owner={dialogs.kind === "keys" ? dialogs.owner : null}
        onClose={() => setDialogs({ kind: "none" })}
        onIssued={(k) => setIssued(k)}
        onConnect={() => setSnippets({ open: true, key: "" })}
      />
      <PermissionsDialog
        owner={dialogs.kind === "perms" ? dialogs.owner : null}
        onClose={() => setDialogs({ kind: "none" })}
      />
      <ClientAgentsDialog
        owner={dialogs.kind === "agents" ? dialogs.owner : null}
        onClose={() => setDialogs({ kind: "none" })}
      />
      <ContextConfigDialog
        owner={
          dialogs.kind === "context" ? { id: dialogs.owner.id, name: dialogs.owner.name } : null
        }
        onClose={() => setDialogs({ kind: "none" })}
      />
      <ThrottleConfigDialog
        owner={
          dialogs.kind === "throttle" ? { id: dialogs.owner.id, name: dialogs.owner.name } : null
        }
        onClose={() => setDialogs({ kind: "none" })}
      />
      {dialogs.kind === "mcp" && (
        <McpPermissionsDialog
          open
          onOpenChange={(o) => !o && setDialogs({ kind: "none" })}
          servers={mcpServers.data ?? []}
          ownerId={dialogs.owner.id}
        />
      )}
      <KeyRevealDialog
        issued={issued}
        onClose={() => setIssued(null)}
        onSnippets={(key) => {
          setIssued(null);
          setSnippets({ open: true, key });
        }}
      />
      <SnippetsDialog
        open={snippets.open}
        initialKey={snippets.key}
        onClose={() => setSnippets({ open: false, key: "" })}
      />
    </Page>
  );
}

const REQ_HEALTH: Record<PermissionRequestStatus, "warn" | "ok" | "down" | "idle"> = {
  pending: "warn",
  approved: "ok",
  rejected: "down",
  revoked: "idle",
};

const REQ_LABEL: Record<PermissionRequestStatus, string> = {
  pending: "Pending",
  approved: "Approved",
  rejected: "Rejected",
  revoked: "Revoked",
};

function PermissionApprovalQueue() {
  const [statusFilter, setStatusFilter] = useState<PermissionRequestStatus | "">("pending");
  const requests = useQuery(allPermissionRequestsQuery(statusFilter));
  const [notes, setNotes] = useState<Record<number, string>>({});

  const invalidate = [
    ["projects", "permission-requests"],
    ["projects", "permissions"],
    ownersQuery.queryKey,
  ];
  const approve = useApiMutation(
    (r: PermissionRequest) => approvePermissionRequest(r.id, notes[r.id]),
    { success: "Request approved and access granted.", invalidate },
  );
  const reject = useApiMutation(
    (r: PermissionRequest) => rejectPermissionRequest(r.id, notes[r.id]),
    { success: "Request rejected.", invalidate },
  );
  const revoke = useApiMutation(
    (r: PermissionRequest) => revokePermissionRequest(r.id, notes[r.id]),
    { success: "Access revoked.", invalidate },
  );

  const columns: Column<PermissionRequest>[] = [
    {
      id: "project",
      header: "Project",
      sortValue: (r) => r.owner_id,
      cell: (r) => (
        <div className="min-w-0">
          <p className="readout truncate font-medium text-ink">{r.owner_id}</p>
          <p className="truncate text-caption text-ink-muted">
            {r.requested_by_email ?? r.requested_by}
          </p>
        </div>
      ),
    },
    {
      id: "backend",
      header: "Server & models",
      sortValue: (r) => r.backend_name,
      cell: (r) => (
        <div className="flex flex-wrap items-center gap-1">
          <span className="readout mr-1 font-semibold">{r.backend_name}</span>
          {r.requested_models.map((m) => (
            <Badge key={m} className="readout">
              {m}
            </Badge>
          ))}
        </div>
      ),
    },
    {
      id: "comment",
      header: "Comment",
      sortValue: (r) => r.comment ?? "",
      cell: (r) => (
        <div className="grid gap-0.5 text-caption">
          <span className="text-ink-muted">{r.comment ?? "—"}</span>
          {r.review_comment && <span className="text-ink-faint">Admin: {r.review_comment}</span>}
        </div>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (r) => r.status,
      cell: (r) => <StatusBadge health={REQ_HEALTH[r.status]} label={REQ_LABEL[r.status]} />,
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (r) =>
        r.status === "pending" || r.status === "approved" ? (
          <div className="flex items-center justify-end gap-1.5">
            <input
              aria-label={`Review note for request ${r.id}`}
              value={notes[r.id] ?? ""}
              onChange={(e) => setNotes((prev) => ({ ...prev, [r.id]: e.target.value }))}
              placeholder="Note..."
              className="h-7 w-32 rounded-control border border-hairline bg-surface px-2 text-xs text-ink placeholder:text-ink-faint"
            />
            {r.status === "pending" && (
              <>
                <Button
                  size="sm"
                  variant="primary"
                  loading={approve.isPending}
                  onClick={() => approve.mutate(r)}
                >
                  <Check aria-hidden /> Approve
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  loading={reject.isPending}
                  onClick={() => reject.mutate(r)}
                >
                  <X aria-hidden /> Reject
                </Button>
              </>
            )}
            {r.status === "approved" && (
              <Button
                size="sm"
                variant="ghost"
                loading={revoke.isPending}
                onClick={() => revoke.mutate(r)}
              >
                <ShieldOff aria-hidden /> Revoke
              </Button>
            )}
          </div>
        ) : (
          <span className="text-caption text-ink-faint">
            {r.reviewed_by_email ?? r.reviewed_by ?? "—"}
          </span>
        ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Permission approval gate"
        description="Review model access requests submitted by project members."
        actions={
          <Select
            aria-label="Filter permission requests by status"
            className="h-8 w-auto text-xs"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as PermissionRequestStatus | "")}
          >
            <option value="pending">Pending</option>
            <option value="approved">Approved</option>
            <option value="rejected">Rejected</option>
            <option value="revoked">Revoked</option>
            <option value="">All statuses</option>
          </Select>
        }
      />
      <DataTable
        compact
        caption="Permission requests"
        rows={requests.data ?? []}
        loading={requests.isPending}
        rowKey={(r) => String(r.id)}
        columns={columns}
        searchText={(r) =>
          `${r.owner_id} ${r.backend_name} ${r.requested_models.join(" ")} ${r.comment ?? ""} ${r.requested_by_email ?? ""}`
        }
        searchLabel="Filter requests"
        empty={
          statusFilter === "pending"
            ? "No pending access requests."
            : "No access requests match this filter."
        }
      />
    </Panel>
  );
}
