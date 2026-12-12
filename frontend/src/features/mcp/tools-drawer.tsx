import { useQuery } from "@tanstack/react-query";
import { CheckCheck, Eye, EyeOff, RefreshCw } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Badge } from "@/components/ui/page";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { useApiMutation } from "@/lib/mutation";
import { type McpServer, type McpTool, mcpKeys, patchTool, refreshTools, toolsQuery } from "./api";
import { definitionChanges } from "./logic";

const STATE_TONE = {
  active: "ok",
  changed: "warn",
  disabled: "neutral",
  removed: "down",
} as const;

const STATE_LABEL = {
  active: "Active",
  changed: "Changed: needs approval",
  disabled: "Disabled",
  removed: "Gone upstream",
} as const;

/** Tools of one server: enable/disable, and approve a changed (rug-pull) definition after a diff. */
export function ToolsDrawer({
  server,
  onOpenChange,
}: {
  server: McpServer | null;
  onOpenChange: (open: boolean) => void;
}) {
  const slug = server?.slug ?? "";
  const tools = useQuery({ ...toolsQuery(slug), enabled: !!server });
  const [review, setReview] = useState<McpTool | null>(null);

  const refresh = useApiMutation(() => refreshTools(slug), {
    success: (r) =>
      `Tools refreshed: ${r.tools.added ?? 0} new, ${r.tools.changed ?? 0} changed, ${r.tools.removed ?? 0} gone`,
    invalidate: [mcpKeys.tools(slug), mcpKeys.servers],
  });
  const toggle = useApiMutation((t: McpTool) => patchTool(slug, t.name, { enabled: !t.enabled }), {
    success: (r) => `${r.name} ${r.enabled ? "enabled" : "disabled"}`,
    invalidate: [mcpKeys.tools(slug), mcpKeys.servers],
  });

  const columns: Column<McpTool>[] = [
    {
      id: "name",
      header: "Tool",
      sortValue: (t) => t.name,
      cell: (t) => (
        <div className="grid gap-0.5">
          <span className="readout font-semibold">{t.name}</span>
          {t.description && (
            <span className="line-clamp-2 text-caption text-ink-muted">{t.description}</span>
          )}
        </div>
      ),
    },
    {
      id: "state",
      header: "State",
      sortValue: (t) => t.state,
      cell: (t) => <Badge tone={STATE_TONE[t.state]}>{STATE_LABEL[t.state]}</Badge>,
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (t) => (
        <RowActions
          actions={[
            {
              icon: CheckCheck,
              label: `Review and approve the new definition of ${t.name}`,
              tone: "accent",
              hidden: t.state !== "changed",
              onClick: () => setReview(t),
            },
            {
              icon: t.enabled ? EyeOff : Eye,
              label: t.enabled ? `Disable ${t.name}` : `Enable ${t.name}`,
              hidden: t.state === "removed",
              loading: toggle.isPending,
              onClick: () => toggle.mutate(t),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <>
      <Dialog
        open={!!server}
        onOpenChange={onOpenChange}
        size="xl"
        title={`Tools on ${slug}`}
        description="Clients see a tool only while it is enabled and its definition matches the approved one. A server that changes a tool's description or schema hides it until you approve the change."
        footer={
          <>
            <Button onClick={() => refresh.mutate(undefined)} loading={refresh.isPending}>
              <RefreshCw aria-hidden />
              Refresh from server
            </Button>
            <Button variant="primary" onClick={() => onOpenChange(false)}>
              Done
            </Button>
          </>
        }
      >
        {tools.isError ? (
          <p className="text-sm text-ink">
            Couldn't load tools. {tools.error instanceof Error ? tools.error.message : ""}
          </p>
        ) : tools.isPending ? (
          <div className="grid gap-2">
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption={`Tools on ${slug}`}
            rows={tools.data}
            columns={columns}
            rowKey={(t) => t.name}
            searchText={(t) => `${t.name} ${t.description ?? ""}`}
            searchLabel="Filter tools"
            initialSort={{ id: "name" }}
            compact
            empty="No tools yet. Refresh to list the server's tools."
          />
        )}
      </Dialog>
      <ApproveDialog slug={slug} tool={review} onOpenChange={(o) => !o && setReview(null)} />
    </>
  );
}

function ApproveDialog({
  slug,
  tool,
  onOpenChange,
}: {
  slug: string;
  tool: McpTool | null;
  onOpenChange: (open: boolean) => void;
}) {
  const confirm = useConfirm();
  const approve = useApiMutation((t: McpTool) => patchTool(slug, t.name, { approve: true }), {
    success: (r) => `New definition of ${r.name} approved`,
    invalidate: [mcpKeys.tools(slug), mcpKeys.servers],
    onSuccess: () => onOpenChange(false),
  });
  const changes = tool ? definitionChanges(tool.approved_definition, tool.definition) : [];

  const onApprove = async () => {
    if (!tool) return;
    if (
      await confirm({
        title: `Approve the new ${tool.name}?`,
        body: "Every key allowed to use this tool will see and call the new definition.",
        confirmLabel: "Approve",
      })
    ) {
      approve.mutate(tool);
    }
  };

  return (
    <Dialog
      open={!!tool}
      onOpenChange={onOpenChange}
      size="xl"
      title={`Definition changed: ${tool?.name ?? ""}`}
      description="Compare what you approved with what the server serves now. Approve only if the change is expected; text aimed at the model (instructions in a description) is the usual sign of a poisoned tool."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Keep hidden</Button>
          <Button variant="primary" onClick={() => void onApprove()} loading={approve.isPending}>
            Approve new definition
          </Button>
        </>
      }
    >
      {changes.length === 0 ? (
        <p className="text-sm text-ink-muted">No field-level difference (ordering only).</p>
      ) : (
        <div className="grid gap-4">
          {changes.map((c) => (
            <section key={c.field} className="grid gap-2">
              <h3 className="text-sm font-semibold text-ink">{c.field}</h3>
              <div className="grid gap-2 md:grid-cols-2">
                <div className="grid gap-1">
                  <span className="text-micro font-semibold text-ink-muted uppercase">
                    Approved
                  </span>
                  <pre className="max-h-64 overflow-auto rounded-control bg-down-soft p-2 text-caption whitespace-pre-wrap text-ink">
                    {c.before}
                  </pre>
                </div>
                <div className="grid gap-1">
                  <span className="text-micro font-semibold text-ink-muted uppercase">
                    Now served
                  </span>
                  <pre className="max-h-64 overflow-auto rounded-control bg-ok-soft p-2 text-caption whitespace-pre-wrap text-ink">
                    {c.after}
                  </pre>
                </div>
              </div>
            </section>
          ))}
        </div>
      )}
    </Dialog>
  );
}
