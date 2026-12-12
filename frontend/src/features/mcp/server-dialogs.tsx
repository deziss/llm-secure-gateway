import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { useApiMutation } from "@/lib/mutation";
import { createServer, type McpServer, mcpKeys, updateServer } from "./api";
import {
  emptyServer,
  type FormErrors,
  type ServerValues,
  serverToValues,
  toServerPayload,
  validateServer,
} from "./logic";

export function ServerDialog({
  open,
  onOpenChange,
  server,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Present = edit. */
  server?: McpServer | null;
}) {
  const editing = !!server;
  const [v, setV] = useState<ServerValues>(server ? serverToValues(server) : emptyServer());
  const [errors, setErrors] = useState<FormErrors>({});
  const set = <K extends keyof ServerValues>(k: K, val: ServerValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));

  const save = useApiMutation(
    () =>
      editing && server
        ? updateServer(server.slug, toServerPayload(v, { editing }))
        : createServer({ ...toServerPayload(v, { editing }), refresh: true }),
    {
      success: (res: McpServer) =>
        res.refresh_error
          ? `Saved '${res.slug}', but tools could not be listed: ${res.refresh_error}`
          : `MCP server '${res.slug}' saved`,
      invalidate: [mcpKeys.servers, mcpKeys.quota],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateServer(v, { editing, hasSecret: server?.has_secret });
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title={editing ? `Edit ${server?.slug}` : "Add MCP server"}
      description="An upstream MCP server (Streamable HTTP). Clients reach it through the gateway with their API key; the upstream only ever sees the credential configured here."
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="mcp-server-form" loading={save.isPending}>
            {editing ? "Save changes" : "Add server"}
          </Button>
        </>
      }
    >
      <form id="mcp-server-form" onSubmit={submit} noValidate className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="Slug"
            error={errors.slug}
            hint={editing ? "The slug cannot change." : "Prefixes tool names: <slug>__<tool>."}
          >
            {(p) => (
              <Input
                {...p}
                className="readout"
                value={v.slug}
                disabled={editing}
                onChange={(e) => set("slug", e.target.value.toLowerCase())}
                autoComplete="off"
              />
            )}
          </Field>
          <Field label="Display name">
            {(p) => (
              <Input
                {...p}
                value={v.name}
                onChange={(e) => set("name", e.target.value)}
                autoComplete="off"
              />
            )}
          </Field>
        </div>
        <Field
          label="MCP endpoint URL"
          error={errors.url}
          hint="https only, unless the server is private and private upstreams are enabled."
        >
          {(p) => (
            <Input
              {...p}
              className="readout"
              value={v.url}
              placeholder="https://mcp.example.com/mcp"
              onChange={(e) => set("url", e.target.value)}
              autoComplete="off"
            />
          )}
        </Field>
        <Field label="Description">
          {(p) => (
            <Input
              {...p}
              value={v.description}
              onChange={(e) => set("description", e.target.value)}
            />
          )}
        </Field>
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Upstream authentication" hint="OAuth modes arrive in a later beta.">
            {(p) => (
              <Select
                {...p}
                value={v.authMode}
                onChange={(e) => set("authMode", e.target.value as ServerValues["authMode"])}
              >
                <option value="none">None</option>
                <option value="static">Static header</option>
              </Select>
            )}
          </Field>
          <Field
            label="Tools without a rule"
            hint="What a key may do when no permission names the tool."
          >
            {(p) => (
              <Select
                {...p}
                value={v.defaultEffect}
                onChange={(e) =>
                  set("defaultEffect", e.target.value as ServerValues["defaultEffect"])
                }
              >
                <option value="deny">Deny (recommended)</option>
                <option value="allow">Allow</option>
              </Select>
            )}
          </Field>
        </div>
        {v.authMode === "static" && (
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Header name" error={errors.headerName}>
              {(p) => (
                <Input
                  {...p}
                  className="readout"
                  value={v.headerName}
                  onChange={(e) => set("headerName", e.target.value)}
                  autoComplete="off"
                />
              )}
            </Field>
            <Field
              label="Header value"
              error={errors.secret}
              hint={
                server?.has_secret
                  ? "Stored encrypted. Leave as is to keep it."
                  : "Stored encrypted."
              }
            >
              {(p) => (
                <Input
                  {...p}
                  type="password"
                  className="readout"
                  value={v.secret}
                  placeholder="Bearer …"
                  onChange={(e) => set("secret", e.target.value)}
                  autoComplete="new-password"
                />
              )}
            </Field>
          </div>
        )}
        <Field label="Timeout (seconds)" error={errors.timeoutS} className="sm:max-w-48">
          {(p) => (
            <Input
              {...p}
              inputMode="numeric"
              value={v.timeoutS}
              onChange={(e) => set("timeoutS", e.target.value)}
            />
          )}
        </Field>
        <Switch
          checked={v.allowPrivate}
          onCheckedChange={(c) => set("allowPrivate", c)}
          label="Private network server"
          description={
            server && !server.private_upstreams_enabled
              ? "Also needs MCP_ALLOW_PRIVATE_UPSTREAMS=true on the gateway, which is off."
              : "Allows loopback and RFC 1918 addresses. Also needs MCP_ALLOW_PRIVATE_UPSTREAMS=true. Metadata and link-local addresses stay blocked."
          }
        />
        <Switch
          checked={v.enabled}
          onCheckedChange={(c) => set("enabled", c)}
          label="Enabled"
          description="Disabled servers keep their settings but expose no tools."
        />
      </form>
    </Dialog>
  );
}
