import { queryOptions, useQuery } from "@tanstack/react-query";
import { Plus, Trash2 } from "lucide-react";
import { type FormEvent, useId, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { enc, type ModelServer, serversKeys, serversQuery } from "./api";
import {
  AUTH_STYLE_LABELS,
  applyProvider,
  type DeploymentRow,
  EMPTY_FORM,
  EMPTY_MODEL_OPTIONS,
  formFromServer,
  groupProviders,
  MAX_CONTEXT_RANGE,
  type ModelOptionsForm,
  type ProviderCatalog,
  type ProviderField,
  type ProviderSpec,
  renderProviderUrl,
  SERVER_TYPE_GROUPS,
  type ServerFormErrors,
  type ServerFormValues,
  type ServerProviderFields,
  storedSecretNames,
  TRANSLATION_OPTIONS,
  toCreatePayload,
  toUpdatePayload,
  usesApiKey,
  validateServerForm,
  visibleProviderFields,
} from "./logic";

const providersQuery = queryOptions({
  queryKey: ["servers", "providers"] as const,
  queryFn: () => api<ProviderCatalog>("/admin/servers/providers"),
  staleTime: 3_600_000,
});

/**
 * Add or edit a model server. `server` set = edit (name is fixed; backend type
 * can be updated). The parent keys this dialog per open, so state starts clean.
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
  const [search, setSearch] = useState("");
  const catalog = useQuery(providersQuery);
  // Model names across the fleet feed the context-fallback suggestions.
  const fleet = useQuery(serversQuery);
  const knownModels = useMemo(
    () => [...new Set((fleet.data ?? []).flatMap((s) => s.models ?? []))].sort(),
    [fleet.data],
  );
  const spec = catalog.data?.providers.find((p) => p.id === values.providerId);
  const groups = useMemo(() => groupProviders(catalog.data, search), [catalog.data, search]);
  const authStyle = values.authStyle || spec?.auth_style || "bearer";
  const storedSecrets = storedSecretNames(
    server as (ModelServer & ServerProviderFields) | undefined,
  );

  const set = <K extends keyof ServerFormValues>(k: K, v: ServerFormValues[K]) =>
    setValues((prev) => ({ ...prev, [k]: v }));
  const setConfig = (name: string, v: string) =>
    setValues((prev) => ({ ...prev, providerConfig: { ...prev.providerConfig, [name]: v } }));
  const setModelOption = (name: string, patch: Partial<ModelOptionsForm>) =>
    setValues((prev) => ({
      ...prev,
      modelOptions: {
        ...prev.modelOptions,
        [name]: { ...(prev.modelOptions[name] ?? EMPTY_MODEL_OPTIONS), ...patch },
      },
    }));
  const setSecret = (name: string, v: string) =>
    setValues((prev) => ({ ...prev, providerSecrets: { ...prev.providerSecrets, [name]: v } }));
  const pickProvider = (id: string) =>
    setValues((prev) =>
      applyProvider(
        prev,
        catalog.data?.providers.find((p) => p.id === id),
      ),
    );

  const save = useApiMutation(
    () =>
      mode === "create"
        ? api<ModelServer>("/admin/servers", {
            method: "POST",
            body: toCreatePayload(values, spec),
          })
        : api<ModelServer>(`/admin/servers/${enc(values.name)}`, {
            method: "PATCH",
            body: toUpdatePayload(
              values,
              spec,
              !!(server as (ModelServer & ServerProviderFields) | undefined)?.provider_id,
            ),
          }),
    {
      success:
        mode === "create"
          ? `Server '${values.name.trim()}' added`
          : `Server '${values.name}' updated`,
      invalidate: [serversKeys.list, serversKeys.circuit, ["ui-context"]],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateServerForm(values, mode, spec);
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
          : "Changes take effect on the next request."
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
        <ProviderPicker
          catalog={catalog.data}
          loading={catalog.isLoading}
          groups={groups}
          search={search}
          onSearch={setSearch}
          value={values.providerId}
          onChange={pickProvider}
        />
        <div className={mode === "edit" ? "grid gap-4 sm:grid-cols-2" : "grid gap-4"}>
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
            <Field label="Name">{(p) => <Input {...p} value={values.name} disabled />}</Field>
          )}
          <Field label="Type" hint={spec ? `Set by the ${spec.label} preset.` : undefined}>
            {(p) => (
              <Select
                {...p}
                value={values.backendType}
                disabled={!!spec}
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
        </div>

        {spec && (
          <ProviderFields
            spec={spec}
            values={values}
            authStyle={authStyle}
            errors={errors.fields}
            storedSecrets={storedSecrets}
            onAuthStyle={(v) => set("authStyle", v)}
            onConfig={setConfig}
            onSecret={setSecret}
            onDeployments={(rows) => set("deployments", rows)}
          />
        )}

        <Field
          label="Base URL"
          error={errors.baseUrl}
          hint={
            spec
              ? "Leave blank to use the preset's URL. Set it for a proxy or private endpoint."
              : "http:// is added when missing. Trailing slashes are removed."
          }
        >
          {(p) => (
            <Input
              {...p}
              className="readout"
              value={values.baseUrl}
              onChange={(e) => set("baseUrl", e.target.value)}
              placeholder={
                spec
                  ? renderProviderUrl(spec, values.providerConfig) || spec.base_url
                  : "http://gpu-01:8000"
              }
              inputMode="url"
              autoComplete="off"
            />
          )}
        </Field>

        {(!spec || usesApiKey(authStyle)) && (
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
        )}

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

        <ModelOptionsEditor
          models={server?.models ?? []}
          options={values.modelOptions}
          known={knownModels}
          error={errors.modelOptions}
          onChange={setModelOption}
        />
      </form>
    </Dialog>
  );
}

/** Searchable, grouped preset picker. "None" keeps the classic engine form. */
function ProviderPicker({
  catalog,
  loading,
  groups,
  search,
  onSearch,
  value,
  onChange,
}: {
  catalog?: ProviderCatalog;
  loading: boolean;
  groups: { label: string; providers: ProviderSpec[] }[];
  search: string;
  onSearch: (v: string) => void;
  value: string;
  onChange: (id: string) => void;
}) {
  const count = groups.reduce((n, g) => n + g.providers.length, 0);
  return (
    <div className="grid gap-4 sm:grid-cols-2">
      <Field
        label="Find a provider"
        hint={
          catalog
            ? `${count} of ${catalog.providers.length} presets match.`
            : loading
              ? "Loading the provider catalog..."
              : "Provider catalog unavailable."
        }
      >
        {(p) => (
          <Input
            {...p}
            type="search"
            value={search}
            onChange={(e) => onSearch(e.target.value)}
            placeholder="Mistral, Bedrock, OpenRouter..."
            autoComplete="off"
          />
        )}
      </Field>
      <Field label="Provider preset">
        {(p) => (
          <Select {...p} value={value} onChange={(e) => onChange(e.target.value)}>
            <option value="">None (self-hosted or custom server)</option>
            {groups.map((g) => (
              <optgroup key={g.label} label={g.label}>
                {g.providers.map((o) => (
                  <option key={o.id} value={o.id}>
                    {o.label}
                  </option>
                ))}
              </optgroup>
            ))}
          </Select>
        )}
      </Field>
    </div>
  );
}

/** Fields of the chosen preset, driven by its spec. */
function ProviderFields({
  spec,
  values,
  authStyle,
  errors,
  storedSecrets,
  onAuthStyle,
  onConfig,
  onSecret,
  onDeployments,
}: {
  spec: ProviderSpec;
  values: ServerFormValues;
  authStyle: string;
  errors?: Record<string, string>;
  storedSecrets: string[];
  onAuthStyle: (v: string) => void;
  onConfig: (name: string, v: string) => void;
  onSecret: (name: string, v: string) => void;
  onDeployments: (rows: DeploymentRow[]) => void;
}) {
  const fields = visibleProviderFields(spec, authStyle, values.providerConfig);
  return (
    <fieldset className="grid gap-4 rounded-control border border-hairline px-4 py-3">
      <legend className="px-1 text-caption font-medium text-ink-muted">
        {spec.label}
        {spec.docs_url && (
          <>
            {" "}
            <a className="underline" href={spec.docs_url} target="_blank" rel="noreferrer">
              docs
            </a>
          </>
        )}
      </legend>
      {spec.notes && <p className="text-caption text-ink-faint">{spec.notes}</p>}
      {spec.auth_styles.length > 1 && (
        <Field label="Authentication">
          {(p) => (
            <Select {...p} value={authStyle} onChange={(e) => onAuthStyle(e.target.value)}>
              {spec.auth_styles.map((s) => (
                <option key={s} value={s}>
                  {AUTH_STYLE_LABELS[s] ?? s}
                </option>
              ))}
            </Select>
          )}
        </Field>
      )}
      {fields.map((f) =>
        f.kind === "json-map" ? (
          <DeploymentMapEditor
            key={f.name}
            field={f}
            rows={values.deployments}
            onChange={onDeployments}
          />
        ) : (
          <SpecField
            key={f.name}
            field={f}
            error={errors?.[f.name]}
            stored={storedSecrets.includes(f.name)}
            value={
              f.target === "secret"
                ? (values.providerSecrets[f.name] ?? "")
                : (values.providerConfig[f.name] ?? "")
            }
            onChange={(v) => (f.target === "secret" ? onSecret(f.name, v) : onConfig(f.name, v))}
          />
        ),
      )}
    </fieldset>
  );
}

function SpecField({
  field: f,
  value,
  error,
  stored,
  onChange,
}: {
  field: ProviderField;
  value: string;
  error?: string;
  stored: boolean;
  onChange: (v: string) => void;
}) {
  const hint =
    f.target === "secret" && stored
      ? `${f.help ? `${f.help} ` : ""}Stored encrypted. Leave blank to keep it.`
      : f.help || undefined;
  return (
    <Field label={f.required ? `${f.label} *` : f.label} hint={hint} error={error}>
      {(p) =>
        f.kind === "select" ? (
          <Select {...p} value={value || f.default} onChange={(e) => onChange(e.target.value)}>
            {f.options.map((o) => (
              <option key={o} value={o}>
                {o}
              </option>
            ))}
          </Select>
        ) : f.kind === "textarea" ? (
          <Textarea
            {...p}
            className="readout"
            rows={6}
            value={value}
            onChange={(e) => onChange(e.target.value)}
            placeholder={stored ? "Unchanged" : '{"type": "service_account", ...}'}
            spellCheck={false}
          />
        ) : (
          <Input
            {...p}
            type={f.kind === "password" ? "password" : "text"}
            value={value}
            onChange={(e) => onChange(e.target.value)}
            placeholder={stored ? "Unchanged" : f.placeholder || f.default}
            autoComplete={f.kind === "password" ? "new-password" : "off"}
          />
        )
      }
    </Field>
  );
}

/** Model name -> deployment name rows (Azure OpenAI deployment mode). */
function DeploymentMapEditor({
  field,
  rows,
  onChange,
}: {
  field: ProviderField;
  rows: DeploymentRow[];
  onChange: (rows: DeploymentRow[]) => void;
}) {
  const update = (i: number, patch: Partial<DeploymentRow>) =>
    onChange(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <div className="grid gap-2">
      <span className="text-caption font-medium">{field.label}</span>
      {field.help && <p className="text-caption text-ink-faint">{field.help}</p>}
      {rows.map((r, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: rows have no stable id while being typed
        <div key={i} className="flex gap-2">
          <Input
            aria-label={`Model ${i + 1}`}
            value={r.model}
            onChange={(e) => update(i, { model: e.target.value })}
            placeholder="gpt-4o"
          />
          <Input
            aria-label={`Deployment ${i + 1}`}
            value={r.deployment}
            onChange={(e) => update(i, { deployment: e.target.value })}
            placeholder="prod-gpt-4o"
          />
          <Button
            aria-label={`Remove mapping ${i + 1}`}
            onClick={() => onChange(rows.filter((_, j) => j !== i))}
          >
            <Trash2 className="size-4" />
          </Button>
        </div>
      ))}
      <div>
        <Button onClick={() => onChange([...rows, { model: "", deployment: "" }])}>
          <Plus className="size-4" /> Add mapping
        </Button>
      </div>
    </div>
  );
}

/** Per-model options (2.7.2): text-only, max context and a context fallback, per model. */
function ModelOptionsEditor({
  models,
  options,
  known,
  error,
  onChange,
}: {
  models: string[];
  options: Record<string, ModelOptionsForm>;
  known: string[];
  error?: string;
  onChange: (model: string, patch: Partial<ModelOptionsForm>) => void;
}) {
  const listId = useId();
  const names = [...new Set([...models, ...Object.keys(options)])];
  return (
    <fieldset className="grid gap-3 rounded-control border border-hairline px-4 py-3">
      <legend className="px-1 text-caption font-medium">Per-model options</legend>
      {names.length === 0 ? (
        <p className="text-caption text-ink-faint">
          Models are listed here once the server is saved and its model list is discovered.
        </p>
      ) : (
        <>
          <datalist id={listId}>
            {known.map((m) => (
              <option key={m} value={m} />
            ))}
          </datalist>
          {names.map((name) => {
            const o = options[name] ?? EMPTY_MODEL_OPTIONS;
            return (
              <div
                key={name}
                className="grid gap-3 border-t border-hairline pt-3 first:border-t-0 first:pt-0"
              >
                <span className="readout break-all text-sm">{name}</span>
                <Switch
                  label="Text-only"
                  description="Describe images before sending; skips the failed first call."
                  checked={o.textOnly}
                  onCheckedChange={(v) => onChange(name, { textOnly: v })}
                />
                <div className="grid gap-3 sm:grid-cols-2">
                  <Field label="Max context" hint="Tokens. Blank keeps the engine's limit.">
                    {(p) => (
                      <Input
                        {...p}
                        type="number"
                        inputMode="numeric"
                        step={1}
                        min={MAX_CONTEXT_RANGE.min}
                        max={MAX_CONTEXT_RANGE.max}
                        placeholder="e.g. 262144"
                        value={o.maxContext}
                        onChange={(e) => onChange(name, { maxContext: e.target.value })}
                      />
                    )}
                  </Field>
                  <Field
                    label="Context fallback"
                    hint="Model or alias to use when the prompt does not fit."
                  >
                    {(p) => (
                      <Input
                        {...p}
                        list={listId}
                        autoComplete="off"
                        maxLength={128}
                        placeholder="big-context"
                        value={o.contextFallback}
                        onChange={(e) => onChange(name, { contextFallback: e.target.value })}
                      />
                    )}
                  </Field>
                </div>
              </div>
            );
          })}
        </>
      )}
      {error && <p className="text-caption text-down">{error}</p>}
    </fieldset>
  );
}
