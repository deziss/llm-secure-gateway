import { useQuery } from "@tanstack/react-query";
import { Eye, KeyRound, Pencil, Plus, ShieldCheck, Trash2 } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import { atLeast, hasCap, type UIContext, useUIContext } from "@/features/session/api";
import { useApiMutation } from "@/lib/mutation";
import { deleteProject, type IssuedKey, type Owner, ownersQuery, userEmailsQuery } from "./api";
import { KeyRevealDialog, KeysDialog } from "./keys-dialog";
import { PermissionsDialog } from "./permissions-dialog";
import { ProjectFormDialog } from "./project-form";
import { initials, ownerLinkLabel, TYPE_LABEL } from "./projects-logic";
import { SnippetsDialog } from "./snippets-dialog";

type Dialogs =
  | { kind: "none" }
  | { kind: "form"; owner: Owner | "new" }
  | { kind: "keys"; owner: Owner }
  | { kind: "perms"; owner: Owner };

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
              href="/app/settings?tab=license"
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
  const [issued, setIssued] = useState<IssuedKey | null>(null);
  const [snippets, setSnippets] = useState<{ open: boolean; key: string }>({
    open: false,
    key: "",
  });

  const emailById = new Map((users.data ?? []).map((u) => [u.id, u.email]));
  const remove = useApiMutation((id: string) => deleteProject(id), {
    success: (_r, id) => `Deleted project ${id}.`,
    invalidate: [ownersQuery.queryKey],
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
        <div className="flex justify-end gap-1">
          <Button size="sm" variant="ghost" onClick={() => setDialogs({ kind: "keys", owner: o })}>
            <KeyRound aria-hidden /> Keys
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setDialogs({ kind: "perms", owner: o })}>
            <Eye aria-hidden /> Permissions
          </Button>
          {isManager && (
            <Button
              size="icon"
              variant="ghost"
              aria-label={`Edit ${o.name}`}
              onClick={() => setDialogs({ kind: "form", owner: o })}
            >
              <Pencil aria-hidden />
            </Button>
          )}
          {isManager && (
            <Button
              size="icon"
              variant="ghost"
              aria-label={`Delete ${o.name}`}
              className="text-down hover:text-down"
              onClick={() => onDelete(o)}
            >
              <Trash2 aria-hidden />
            </Button>
          )}
        </div>
      ),
    },
  ];

  return (
    <Page>
      <PageHeader
        title="Projects & keys"
        description="Projects hold API keys, model permissions and access settings."
        actions={
          isManager && (
            <Button variant="primary" onClick={() => setDialogs({ kind: "form", owner: "new" })}>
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
          rows={owners.data}
          loading={owners.isPending}
          rowKey={(o) => o.id}
          columns={columns}
          searchText={(o) => `${o.name} ${o.id} ${o.description ?? ""}`}
          searchLabel="Filter projects"
          initialSort={{ id: "project" }}
          empty={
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
          }
        />
      </Panel>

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
