import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { useApiMutation } from "@/lib/mutation";
import { createProject, type Owner, ownersQuery, updateProject } from "./api";
import {
  EMPTY_PROJECT,
  KEY_MAX_MAX,
  KEY_MAX_MIN,
  type ProjectFormErrors,
  type ProjectFormValues,
  projectBody,
  projectToForm,
  TYPE_OPTIONS,
  validateProject,
} from "./projects-logic";

/** Create (owner undefined) or edit a project. Edit cannot change the ID. */
export function ProjectFormDialog({
  owner,
  onClose,
}: {
  owner: Owner | "new" | null;
  onClose: () => void;
}) {
  const open = owner !== null;
  const editing = owner !== null && owner !== "new" ? owner : null;
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => !o && onClose()}
      title={editing ? "Edit project" : "New project"}
      description={
        editing
          ? "Changes apply to the next request. Keys stay as they are."
          : "A project holds API keys, model permissions and access settings."
      }
      size="md"
    >
      {open && <ProjectForm key={editing?.id ?? "new"} editing={editing} onDone={onClose} />}
    </Dialog>
  );
}

function ProjectForm({ editing, onDone }: { editing: Owner | null; onDone: () => void }) {
  const [values, setValues] = useState<ProjectFormValues>(() =>
    editing ? projectToForm(editing) : EMPTY_PROJECT,
  );
  const [errors, setErrors] = useState<ProjectFormErrors>({});
  const set = <K extends keyof ProjectFormValues>(k: K, v: ProjectFormValues[K]) =>
    setValues((prev) => ({ ...prev, [k]: v }));

  const save = useApiMutation(
    (v: ProjectFormValues) =>
      editing
        ? updateProject(editing.id, projectBody(v, false))
        : createProject(projectBody(v, true)),
    {
      success: (_r, v) => (editing ? `Saved ${v.name.trim()}.` : `Created project ${v.id.trim()}.`),
      invalidate: [ownersQuery.queryKey, ["ui-context"]],
      onSuccess: onDone,
    },
  );

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const found = validateProject(values, !editing);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    save.mutate(values);
  }

  return (
    <form onSubmit={submit} noValidate className="grid gap-4">
      {!editing && (
        <Field
          label="Project ID"
          hint="Unique. Clients never see it; it names the project here."
          error={errors.id}
        >
          {(p) => (
            <Input
              {...p}
              value={values.id}
              onChange={(e) => set("id", e.target.value)}
              autoComplete="off"
              className="readout"
            />
          )}
        </Field>
      )}
      <Field label="Display name" error={errors.name}>
        {(p) => <Input {...p} value={values.name} onChange={(e) => set("name", e.target.value)} />}
      </Field>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Contact email" hint="Optional." error={errors.email}>
          {(p) => (
            <Input
              {...p}
              type="email"
              value={values.email}
              onChange={(e) => set("email", e.target.value)}
            />
          )}
        </Field>
        <Field label="Type">
          {(p) => (
            <Select
              {...p}
              value={values.type}
              onChange={(e) => set("type", e.target.value as ProjectFormValues["type"])}
            >
              {TYPE_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </Select>
          )}
        </Field>
      </div>
      <Field label="Description" hint="Optional. Shown in the project list.">
        {(p) => (
          <Input
            {...p}
            value={values.description}
            onChange={(e) => set("description", e.target.value)}
          />
        )}
      </Field>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field
          label="Max active API keys"
          hint={`From ${KEY_MAX_MIN} to ${KEY_MAX_MAX}. Issuing past this limit is refused.`}
          error={errors.maxKeys}
        >
          {(p) => (
            <Input
              {...p}
              type="number"
              inputMode="numeric"
              min={KEY_MAX_MIN}
              max={KEY_MAX_MAX}
              value={values.maxKeys}
              onChange={(e) => set("maxKeys", e.target.value)}
              className="readout max-w-32"
            />
          )}
        </Field>
        <Field
          label="Monthly budget (USD)"
          hint="Optional. Blank means unlimited."
          error={errors.monthlyBudget}
        >
          {(p) => (
            <Input
              {...p}
              type="number"
              inputMode="decimal"
              min={0}
              step="any"
              placeholder="Unlimited"
              value={values.monthlyBudget}
              onChange={(e) => set("monthlyBudget", e.target.value)}
              className="readout max-w-40"
            />
          )}
        </Field>
      </div>
      <Checkbox
        label="Security hardening: block dangerous endpoints for this project"
        checked={values.blockEndpoints}
        onChange={(e) => set("blockEndpoints", e.target.checked)}
      />
      {editing && (
        <Switch
          checked={values.isActive}
          onCheckedChange={(v) => set("isActive", v)}
          label="Active"
          description="Deactivating rejects every API request made with this project's keys."
        />
      )}
      <div className="flex justify-end gap-2 border-t border-hairline pt-4">
        <Button onClick={onDone}>Cancel</Button>
        <Button type="submit" variant="primary" loading={save.isPending}>
          {editing ? "Save changes" : "Create project"}
        </Button>
      </div>
    </form>
  );
}
