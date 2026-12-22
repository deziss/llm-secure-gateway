import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { api } from "@/lib/api";
import { type SystemSetting, settingsKeys } from "./api";
import type { SettingValues } from "./controls";

const KEYS = [
  "SUPPORT_CONTACT_NAME",
  "SUPPORT_EMAIL",
  "SUPPORT_URL",
  "SUPPORT_DOCS_URL",
  "SUPPORT_NOTES",
] as const;

type SupportKey = (typeof KEYS)[number];

/** Admin form to configure public contact and support details shown on /guides?tab=support. */
export function SupportSettingsPanel({ values }: { values: SettingValues }) {
  const qc = useQueryClient();
  const [form, setForm] = useState<Record<SupportKey, string>>(() => ({
    SUPPORT_CONTACT_NAME: values.get("SUPPORT_CONTACT_NAME") ?? "",
    SUPPORT_EMAIL: values.get("SUPPORT_EMAIL") ?? "",
    SUPPORT_URL: values.get("SUPPORT_URL") ?? "",
    SUPPORT_DOCS_URL: values.get("SUPPORT_DOCS_URL") ?? "",
    SUPPORT_NOTES: values.get("SUPPORT_NOTES") ?? "",
  }));
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setForm({
      SUPPORT_CONTACT_NAME: values.get("SUPPORT_CONTACT_NAME") ?? "",
      SUPPORT_EMAIL: values.get("SUPPORT_EMAIL") ?? "",
      SUPPORT_URL: values.get("SUPPORT_URL") ?? "",
      SUPPORT_DOCS_URL: values.get("SUPPORT_DOCS_URL") ?? "",
      SUPPORT_NOTES: values.get("SUPPORT_NOTES") ?? "",
    });
  }, [values]);

  const dirty = KEYS.some((k) => form[k].trim() !== (values.get(k) ?? "").trim());

  const save = async () => {
    setSaving(true);
    try {
      const changed = KEYS.filter((k) => form[k].trim() !== (values.get(k) ?? "").trim());
      for (const key of changed) {
        await api<SystemSetting>(`/admin/settings/${key}`, {
          method: "PATCH",
          body: { value: form[key].trim() },
        });
      }
      await Promise.all([
        qc.invalidateQueries({ queryKey: settingsKeys.settings }),
        qc.invalidateQueries({ queryKey: ["ui-context"] }),
      ]);
      toast.success("Contact & support details updated.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not save support details.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Panel>
      <PanelHeader
        title="Contact & support details"
        description="Shown publicly on /guides?tab=support (no sign-in required). Leave blank to use defaults."
      />
      <form
        className="grid gap-4 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="Support team / contact name"
            hint="Optional. e.g. Platform Engineering Team"
          >
            {(p) => (
              <Input
                {...p}
                maxLength={128}
                placeholder="Platform Engineering Team"
                value={form.SUPPORT_CONTACT_NAME}
                onChange={(e) => setForm((f) => ({ ...f, SUPPORT_CONTACT_NAME: e.target.value }))}
              />
            )}
          </Field>
          <Field
            label="Support email"
            hint="Shown as a clickable mailto: link on the support page."
          >
            {(p) => (
              <Input
                {...p}
                type="email"
                maxLength={256}
                placeholder="support@company.com"
                value={form.SUPPORT_EMAIL}
                onChange={(e) => setForm((f) => ({ ...f, SUPPORT_EMAIL: e.target.value }))}
              />
            )}
          </Field>
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field
            label="Support / ticket URL"
            hint="Optional. Overrides the default GitHub Issues link."
          >
            {(p) => (
              <Input
                {...p}
                maxLength={512}
                placeholder="https://support.company.com"
                value={form.SUPPORT_URL}
                onChange={(e) => setForm((f) => ({ ...f, SUPPORT_URL: e.target.value }))}
              />
            )}
          </Field>
          <Field
            label="External docs URL"
            hint="Optional. Adds an extra documentation link on the support page."
          >
            {(p) => (
              <Input
                {...p}
                maxLength={512}
                placeholder="https://docs.company.com"
                value={form.SUPPORT_DOCS_URL}
                onChange={(e) => setForm((f) => ({ ...f, SUPPORT_DOCS_URL: e.target.value }))}
              />
            )}
          </Field>
        </div>

        <Field
          label="Support hours / escalation note"
          hint="Optional. Displayed in the Contact card (max 500 characters)."
        >
          {(p) => (
            <textarea
              {...p}
              rows={2}
              maxLength={500}
              placeholder="Mon–Fri 09:00–18:00 UTC. For urgent outages, page #oncall-llm."
              className="w-full rounded-control border border-hairline bg-inset px-3 py-2 text-sm text-ink placeholder:text-ink-faint transition-colors focus-visible:border-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 aria-invalid:border-down disabled:opacity-50"
              value={form.SUPPORT_NOTES}
              onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                setForm((f) => ({ ...f, SUPPORT_NOTES: e.target.value }))
              }
            />
          )}
        </Field>

        <div className="flex items-center justify-end gap-2">
          <Button type="submit" variant="primary" disabled={!dirty || saving}>
            {saving ? "Saving…" : "Save support details"}
          </Button>
        </div>
      </form>
    </Panel>
  );
}
