import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { useApiMutation } from "@/lib/mutation";
import { createServer, type McpServer, mcpKeys, updateServer } from "./api";
import {
  AUTH_MODES,
  emptyServer,
  type FormErrors,
  isOAuthMode,
  type ServerValues,
  serverToValues,
  TRANSPORTS,
  toServerPayload,
  validateServer,
} from "./logic";

export function ServerDialog({
  open,
  onOpenChange,
  server,
  stdioUpstreamsEnabled,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Present = edit. */
  server?: McpServer | null;
  stdioUpstreamsEnabled?: boolean;
}) {
  const editing = !!server;
  const [v, setV] = useState<ServerValues>(server ? serverToValues(server) : emptyServer());
  const [errors, setErrors] = useState<FormErrors>({});
  const set = <K extends keyof ServerValues>(k: K, val: ServerValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));
  const isStdio = v.transport === "stdio";
  const stdioEnabled = server?.stdio_upstreams_enabled ?? stdioUpstreamsEnabled;
  const envKeys = server?.stdio_env_keys ?? [];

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
      description="An upstream MCP server (Streamable HTTP, Legacy HTTP+SSE, or local stdio). Clients reach it through the gateway with their API key; the upstream only ever sees the credential configured here."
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
        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="Transport"
            hint={
              isStdio
                ? `Defaults to stdio://${v.slug.trim() || "<slug>"}.`
                : "How the gateway connects to this upstream server."
            }
          >
            {(p) => (
              <Select
                {...p}
                value={v.transport}
                onChange={(e) => set("transport", e.target.value as ServerValues["transport"])}
              >
                {TRANSPORTS.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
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
        {isStdio ? (
          <fieldset className="grid gap-4 rounded-md border border-hairline p-3">
            <legend className="px-1 text-sm font-medium">Local stdio subprocess</legend>
            {stdioEnabled === false && (
              <div
                role="status"
                className="rounded-control border border-hairline bg-warn-soft px-3 py-2 text-sm text-ink"
              >
                Stdio upstreams are disabled on this gateway. Set{" "}
                <code className="readout">MCP_ALLOW_STDIO_UPSTREAMS=true</code> and{" "}
                <code className="readout">MCP_STDIO_ALLOWED_COMMANDS</code> on the gateway before
                saving a stdio server.
              </div>
            )}
            <div className="grid gap-4 sm:grid-cols-2">
              <Field
                label="Command"
                error={errors.stdioCommand}
                hint={
                  stdioEnabled === undefined
                    ? "Requires MCP_ALLOW_STDIO_UPSTREAMS=true and MCP_STDIO_ALLOWED_COMMANDS."
                    : "Must be listed in MCP_STDIO_ALLOWED_COMMANDS."
                }
              >
                {(p) => (
                  <Input
                    {...p}
                    className="readout"
                    value={v.stdioCommand}
                    placeholder="npx"
                    onChange={(e) => set("stdioCommand", e.target.value)}
                    autoComplete="off"
                  />
                )}
              </Field>
              <Field
                label="Working directory (optional)"
                error={errors.stdioCwd}
                hint="Directory the subprocess starts in."
              >
                {(p) => (
                  <Input
                    {...p}
                    className="readout"
                    value={v.stdioCwd}
                    placeholder="/srv/mcp"
                    onChange={(e) => set("stdioCwd", e.target.value)}
                    autoComplete="off"
                  />
                )}
              </Field>
            </div>
            <Field
              label="Arguments (one per line or space-separated)"
              error={errors.stdioArgs}
              hint="Passed directly to exec without a shell."
            >
              {(p) => (
                <Textarea
                  {...p}
                  className="readout min-h-20"
                  value={v.stdioArgs}
                  placeholder={"-y\n@modelcontextprotocol/server-filesystem\n/data"}
                  onChange={(e) => set("stdioArgs", e.target.value)}
                  autoComplete="off"
                />
              )}
            </Field>
            <Field
              label="Environment variables (KEY=VALUE, stored encrypted)"
              error={errors.stdioEnv}
              hint={
                envKeys.length > 0
                  ? `Stored keys: ${envKeys.join(", ")}. Leave empty to keep them unchanged; JSON object format is also accepted.`
                  : "One KEY=VALUE per line or a JSON object. Stored encrypted."
              }
            >
              {(p) => (
                <Textarea
                  {...p}
                  className="readout min-h-20"
                  value={v.stdioEnv}
                  placeholder={"API_KEY=your-secret\nLOG_LEVEL=info"}
                  onChange={(e) => set("stdioEnv", e.target.value)}
                  autoComplete="off"
                />
              )}
            </Field>
            <p className="text-caption text-ink-faint">
              Endpoint identifier:{" "}
              <code className="readout">{`stdio://${v.slug.trim() || "<slug>"}`}</code> (URL is
              optional).
            </p>
          </fieldset>
        ) : (
          <>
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
            <Field
              label="Upstream authentication"
              hint="The client's own key or token is never forwarded."
            >
              {(p) => (
                <Select
                  {...p}
                  value={v.authMode}
                  onChange={(e) => set("authMode", e.target.value as ServerValues["authMode"])}
                >
                  {AUTH_MODES.map((m) => (
                    <option key={m.value} value={m.value}>
                      {m.label}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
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
            {isOAuthMode(v.authMode) && (
              <OAuthFields v={v} set={set} errors={errors} hasSecret={!!server?.has_secret} />
            )}
          </>
        )}
        <Field label="Description">
          {(p) => (
            <Input
              {...p}
              value={v.description}
              onChange={(e) => set("description", e.target.value)}
            />
          )}
        </Field>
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
        {!isStdio && (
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
        )}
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

const MODE_HELP: Record<string, string> = {
  client_credentials:
    "One token for the whole gateway, from the upstream's authorization server (client credentials grant).",
  oauth_user:
    "Each user connects their own upstream account under Connected apps. Users who have not connected see no tools from this server.",
  token_exchange:
    "The gateway signs an assertion about the user (RFC 8693 token exchange) and swaps it for an upstream token. The upstream must trust this gateway's JWKS.",
};

function OAuthFields({
  v,
  set,
  errors,
  hasSecret,
}: {
  v: ServerValues;
  set: <K extends keyof ServerValues>(k: K, val: ServerValues[K]) => void;
  errors: FormErrors;
  hasSecret: boolean;
}) {
  const text = (k: keyof ServerValues, label: string, hint?: string, placeholder?: string) => (
    <Field label={label} error={errors[k]} hint={hint}>
      {(p) => (
        <Input
          {...p}
          className="readout"
          value={String(v[k])}
          placeholder={placeholder}
          onChange={(e) => set(k, e.target.value as never)}
          autoComplete="off"
        />
      )}
    </Field>
  );
  return (
    <fieldset className="grid gap-4 rounded-md border border-hairline p-3">
      <legend className="px-1 text-sm font-medium">OAuth</legend>
      <p className="text-sm text-ink-muted">{MODE_HELP[v.authMode]}</p>
      <div className="grid gap-4 sm:grid-cols-2">
        {text(
          "authorizationServer",
          "Authorization server (issuer)",
          "Leave empty to discover it from the server.",
          "https://auth.example.com",
        )}
        {text("scope", "Scope", "Space-separated; optional.")}
      </div>
      {v.authMode === "oauth_user" && (
        <Field
          label="Gateway client registration"
          hint="How the gateway identifies itself to the upstream authorization server."
        >
          {(p) => (
            <Select
              {...p}
              value={v.clientRegistration}
              onChange={(e) =>
                set("clientRegistration", e.target.value as ServerValues["clientRegistration"])
              }
            >
              <option value="auto">Automatic (client ID below, else metadata document)</option>
              <option value="cimd">Client metadata document (the gateway's URL)</option>
              <option value="preregistered">Pre-registered client ID</option>
              <option value="dcr">Dynamic registration at the upstream</option>
            </Select>
          )}
        </Field>
      )}
      <div className="grid gap-4 sm:grid-cols-2">
        {text(
          "clientId",
          "Client ID",
          v.authMode === "client_credentials" ? "Required." : "Optional for this mode.",
        )}
        <Field
          label="Client secret"
          error={errors.secret}
          hint={
            hasSecret ? "Stored encrypted. Leave as is to keep it." : "Stored encrypted; optional."
          }
        >
          {(p) => (
            <Input
              {...p}
              type="password"
              className="readout"
              value={v.secret}
              onChange={(e) => set("secret", e.target.value)}
              autoComplete="new-password"
            />
          )}
        </Field>
      </div>
      {v.authMode === "token_exchange" &&
        text("audience", "Audience", "Optional RFC 8693 audience.")}
      <details className="grid gap-4">
        <summary className="cursor-pointer text-sm">Air-gapped: set endpoints by hand</summary>
        <div className="mt-3 grid gap-4 sm:grid-cols-2">
          {text("tokenEndpoint", "Token endpoint", undefined, "https://auth.example.com/token")}
          {v.authMode === "oauth_user" &&
            text(
              "authorizationEndpoint",
              "Authorization endpoint",
              undefined,
              "https://auth.example.com/authorize",
            )}
        </div>
      </details>
    </fieldset>
  );
}
