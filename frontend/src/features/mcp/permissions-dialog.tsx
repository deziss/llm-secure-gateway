import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/page";
import { RowActions } from "@/components/ui/row-actions";
import { ownerKeysQuery, ownersQuery } from "@/features/projects/api";
import { useApiMutation } from "@/lib/mutation";
import {
  createPermission,
  deletePermission,
  type McpPermission,
  type McpServer,
  mcpKeys,
  permissionsQuery,
} from "./api";
import {
  type FormErrors,
  type PermissionValues,
  toPermissionPayload,
  validatePermission,
} from "./logic";

/**
 * Tool allow/deny rules for projects and single keys. Deny always wins; with no
 * matching rule the server's default applies (deny unless changed).
 */
export function PermissionsDialog({
  open,
  onOpenChange,
  servers,
  ownerId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  servers: McpServer[];
  /** Preselect and filter to one project (row action on Projects). */
  ownerId?: string;
}) {
  const perms = useQuery({ ...permissionsQuery, enabled: open });
  const owners = useQuery({ ...ownersQuery, enabled: open });
  const [v, setV] = useState<PermissionValues>({
    subjectType: "owner",
    subject: ownerId ?? "",
    server: "",
    tool: "*",
    effect: "allow",
  });
  const [keyOwner, setKeyOwner] = useState(ownerId ?? "");
  const keys = useQuery({ ...ownerKeysQuery(keyOwner), enabled: open && !!keyOwner });
  const [errors, setErrors] = useState<FormErrors>({});
  const set = <K extends keyof PermissionValues>(k: K, val: PermissionValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));

  const add = useApiMutation(() => createPermission(toPermissionPayload(v)), {
    success: "Rule added",
    invalidate: [mcpKeys.permissions],
    onSuccess: () => setV((p) => ({ ...p, tool: "*" })),
  });
  const remove = useApiMutation((id: number) => deletePermission(id), {
    success: "Rule removed",
    invalidate: [mcpKeys.permissions],
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validatePermission(v);
    setErrors(found);
    if (Object.keys(found).length === 0) add.mutate(undefined);
  };

  const rows = (perms.data ?? []).filter((r) => !ownerId || r.owner_id === ownerId);
  const columns: Column<McpPermission>[] = [
    {
      id: "subject",
      header: "Applies to",
      sortValue: (r) => r.subject,
      cell: (r) => (
        <span className="flex items-center gap-2">
          <Badge>{r.subject_type === "key" ? "Key" : "Project"}</Badge>
          <span className="readout">{r.subject}</span>
        </span>
      ),
    },
    {
      id: "server",
      header: "Server",
      sortValue: (r) => r.server ?? "",
      cell: (r) => r.server ?? <span className="text-ink-faint">Every server</span>,
    },
    {
      id: "tool",
      header: "Tool",
      sortValue: (r) => r.tool,
      cell: (r) => <span className="readout">{r.tool}</span>,
    },
    {
      id: "effect",
      header: "Effect",
      sortValue: (r) => r.effect,
      cell: (r) => <Badge tone={r.effect === "allow" ? "ok" : "down"}>{r.effect}</Badge>,
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (r) => (
        <RowActions
          actions={[
            {
              icon: Trash2,
              label: `Remove rule ${r.tool} for ${r.subject}`,
              tone: "danger",
              onClick: () => remove.mutate(r.id),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="xl"
      title="MCP tool permissions"
      description="Rules on a key are checked with its project's rules; any matching deny wins, then any allow. Without a match the server's default applies. Keys also need the mcp:tools scope."
      footer={<Button onClick={() => onOpenChange(false)}>Close</Button>}
    >
      <div className="grid gap-4">
        <form onSubmit={submit} noValidate className="grid items-start gap-3 md:grid-cols-6">
          <Field label="Applies to">
            {(p) => (
              <Select
                {...p}
                value={v.subjectType}
                onChange={(e) => {
                  set("subjectType", e.target.value as PermissionValues["subjectType"]);
                  set("subject", e.target.value === "owner" ? keyOwner : "");
                }}
              >
                <option value="owner">Project</option>
                <option value="key">One key</option>
              </Select>
            )}
          </Field>
          <Field label="Project" error={v.subjectType === "owner" ? errors.subject : undefined}>
            {(p) => (
              <Select
                {...p}
                value={v.subjectType === "owner" ? v.subject : keyOwner}
                onChange={(e) => {
                  setKeyOwner(e.target.value);
                  if (v.subjectType === "owner") set("subject", e.target.value);
                  else set("subject", "");
                }}
              >
                <option value="">Choose a project</option>
                {(owners.data ?? []).map((o) => (
                  <option key={o.id} value={o.id}>
                    {o.name}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          {v.subjectType === "key" ? (
            <Field label="Key" error={errors.subject}>
              {(p) => (
                <Select {...p} value={v.subject} onChange={(e) => set("subject", e.target.value)}>
                  <option value="">Choose a key</option>
                  {(keys.data ?? [])
                    .filter((k) => k.is_active)
                    .map((k) => (
                      <option key={k.prefix} value={k.prefix}>
                        {k.prefix}
                      </option>
                    ))}
                </Select>
              )}
            </Field>
          ) : (
            <div className="hidden md:block" />
          )}
          <Field label="Server">
            {(p) => (
              <Select {...p} value={v.server} onChange={(e) => set("server", e.target.value)}>
                <option value="">Every server</option>
                {servers.map((s) => (
                  <option key={s.slug} value={s.slug}>
                    {s.slug}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Tool" error={errors.tool} hint="Name, prefix*, or *">
            {(p) => (
              <Input
                {...p}
                className="readout"
                value={v.tool}
                onChange={(e) => set("tool", e.target.value)}
                autoComplete="off"
              />
            )}
          </Field>
          <Field label="Effect">
            {(p) => (
              <Select
                {...p}
                value={v.effect}
                onChange={(e) => set("effect", e.target.value as PermissionValues["effect"])}
              >
                <option value="allow">Allow</option>
                <option value="deny">Deny</option>
              </Select>
            )}
          </Field>
          <div className="md:col-span-6 flex justify-end">
            <Button variant="primary" type="submit" loading={add.isPending}>
              Add rule
            </Button>
          </div>
        </form>
        <DataTable
          caption="MCP tool permissions"
          rows={perms.isPending ? undefined : rows}
          loading={perms.isPending}
          columns={columns}
          rowKey={(r) => String(r.id)}
          searchText={(r) => `${r.subject} ${r.server ?? ""} ${r.tool} ${r.effect}`}
          searchLabel="Filter rules"
          initialSort={{ id: "subject" }}
          compact
          empty="No rules yet. Without rules, keys get each server's default (deny unless changed)."
        />
      </div>
    </Dialog>
  );
}
