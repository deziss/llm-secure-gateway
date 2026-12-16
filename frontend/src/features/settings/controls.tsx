import { Switch } from "@/components/ui/field";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { type SystemSetting, settingsKeys } from "./api";
import { parseBool } from "./logic";

export type SettingValues = Map<string, string>;

export const settingValues = (rows: SystemSetting[] | undefined): SettingValues =>
  new Map((rows ?? []).map((s) => [s.key, s.value]));

/** Writes one setting. Errors toast through useApiMutation; success re-reads the settings list. */
export function useSaveSetting(success?: string) {
  return useApiMutation(
    ({ key, value }: { key: string; value: string }) =>
      api<SystemSetting>(`/admin/settings/${key}`, { method: "PATCH", body: { value } }),
    { invalidate: [settingsKeys.settings], success },
  );
}

/** One on/off setting, saved on change. The switch shows the stored value until the save lands. */
export function SettingSwitch({
  settingKey,
  values,
  label,
  description,
  disabled,
  success,
  defaultOn = false,
}: {
  settingKey: string;
  values: SettingValues;
  label: string;
  description?: string;
  disabled?: boolean;
  success?: string;
  /** Value shown when the setting was never saved (the server's own default). */
  defaultOn?: boolean;
}) {
  const save = useSaveSetting(success);
  const stored = values.get(settingKey);
  return (
    <Switch
      checked={stored === undefined || stored === "" ? defaultOn : parseBool(stored)}
      disabled={disabled || save.isPending}
      label={label}
      description={description}
      onCheckedChange={(on) => save.mutate({ key: settingKey, value: on ? "true" : "false" })}
    />
  );
}
