import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { enc, type ModelServer, serversKeys } from "./api";
import {
  EMPTY_FORM,
  formFromServer,
  SERVER_TYPE_GROUPS,
  type ServerFormErrors,
  type ServerFormValues,
  serverTypeLabel,
  TRANSLATION_OPTIONS,
  toCreatePayload,
  toUpdatePayload,
  validateServerForm,
} from "./logic";

/**
 * Add or edit a model server. `server` set = edit (name and type are fixed; the
 * API cannot change either). The parent keys this dialog per open, so state starts clean.
 */
export function ServerFormDialog({
  open,
  onOpenChange,
  server,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  server?: ModelServer;
}) {
  const mode = server ? "edit" : "create";
  const [values, setValues] = useState<ServerFormValues>(() =>
    server ? formFromServer(server) : EMPTY_FORM,
  );
  const [errors, setErrors] = useState<ServerFormErrors>({});

  const set = <K extends keyof ServerFormValues>(k: K, v: ServerFormValues[K]) =>
    setValues((prev) => ({ ...prev, [k]: v }));

  const save = useApiMutation(
    () =>
      mode === "create"
        ? api<ModelServer>("/admin/servers", { method: "POST", body: toCreatePayload(values) })
        : api<ModelServer>(`/admin/servers/${enc(values.name)}`, {
            method: "PATCH",
            body: toUpdatePayload(values),
          }),
    {
      success:
        mode === "create"
          ? `Server '${values.name.trim()}' added`
          : `Server '${values.name}' updated`,
      invalidate: [serversKeys.list, serversKeys.circuit],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateServerForm(values, mode);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title={mode === "create" ? "Add model server" : `Edit ${server?.name}`}
      description={
        mode === "create"
          ? "Register an upstream the gateway can route to. Models are discovered on save when the server answers."
          : "Changes take effect on the next request. The type cannot change; delete and re-add the server to switch it."
      }
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="server-form" loading={save.isPending}>
            {mode === "create" ? "Add server" : "Save changes"}
          </Button>
        </>
      }
    >
      <form id="server-form" onSubmit={submit} noValidate className="grid gap-4">
        {mode === "create" ? (
          <Field
            label="Name"
            error={errors.name}
            hint="Unique. Used in aliases, bots and permissions."
          >
            {(p) => (
              <Input
                {...p}
                value={values.name}
                onChange={(e) => set("name", e.target.value)}
                autoComplete="off"
                maxLength={128}
              />
            )}
          </Field>
        ) : (
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Name">{(p) => <Input {...p} value={values.name} disabled />}</Field>
            <Field label="Type">
              {(p) => <Input {...p} value={serverTypeLabel(values.backendType)} disabled />}
            </Field>
          </div>
        )}

        {mode === "create" && (
          <Field label="Type">
            {(p) => (
              <Select
                {...p}
                value={values.backendType}
                onChange={(e) => set("backendType", e.target.value)}
              >
                {SERVER_TYPE_GROUPS.map((g) => (
                  <optgroup key={g.label} label={g.label}>
                    {g.options.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </Select>
            )}
          </Field>
        )}

        <Field
          label="Base URL"
          error={errors.baseUrl}
          hint="http:// is added when missing. Trailing slashes are removed."
        >
          {(p) => (
            <Input
              {...p}
              className="readout"
              value={values.baseUrl}
              onChange={(e) => set("baseUrl", e.target.value)}
              placeholder="http://gpu-01:8000"
              inputMode="url"
              autoComplete="off"
            />
          )}
        </Field>

        <Field
          label="API key"
          hint={
            mode === "edit" && server?.api_key
              ? `Stored as ${server.api_key}. Leave blank to keep it.`
              : "Optional. Stored encrypted."
          }
        >
          {(p) => (
            <Input
              {...p}
              type="password"
              value={values.apiKey}
              onChange={(e) => set("apiKey", e.target.value)}
              autoComplete="new-password"
              placeholder={mode === "edit" ? "Unchanged" : ""}
            />
          )}
        </Field>

        <details
          className="rounded-control border border-hairline px-4 py-3"
          open={mode === "edit" && !!(server?.metrics_url || server?.dashboard_url)}
        >
          <summary className="cursor-pointer text-caption font-medium text-ink-muted">
            Engine metrics (optional)
          </summary>
          <div className="mt-3 grid gap-4">
            <Field
              label="Metrics URL"
              hint="Prometheus endpoint when it is not <server>/metrics, for example Ray's metrics port or Triton on :8002."
            >
              {(p) => (
                <Input
                  {...p}
                  className="readout"
                  value={values.metricsUrl}
                  onChange={(e) => set("metricsUrl", e.target.value)}
                  placeholder="http://gpu-01:8080/metrics"
                  autoComplete="off"
                />
              )}
            </Field>
            <Field
              label="Ray dashboard URL"
              hint="Read for Ray Serve application and deployment status."
            >
              {(p) => (
                <Input
                  {...p}
                  className="readout"
                  value={values.dashboardUrl}
                  onChange={(e) => set("dashboardUrl", e.target.value)}
                  placeholder="http://ray-head:8265"
                  autoComplete="off"
                />
              )}
            </Field>
          </div>
        </details>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Protocol translation">
            {(p) => (
              <Select
                {...p}
                value={values.translationMode}
                onChange={(e) =>
                  set("translationMode", e.target.value as ServerFormValues["translationMode"])
                }
              >
                {TRANSLATION_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <div className="flex items-end">
            <Checkbox
              label="Normalize thinking blocks"
              checked={values.normalizeThinking}
              onChange={(e) => set("normalizeThinking", e.target.checked)}
            />
          </div>
        </div>

        {mode === "edit" && (
          <Field label="Allowed endpoints" hint="One per line. * allows every endpoint.">
            {(p) => (
              <Textarea
                {...p}
                className="readout"
                value={values.allowedEndpoints}
                onChange={(e) => set("allowedEndpoints", e.target.value)}
                rows={4}
              />
            )}
          </Field>
        )}
      </form>
    </Dialog>
  );
}
