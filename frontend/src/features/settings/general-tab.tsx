import { setTheme, type ThemeChoice, useTheme } from "@/app/theme";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { SettingSwitch, type SettingValues } from "./controls";
import { Divider } from "./parts";

const THEME_OPTIONS: { value: ThemeChoice; label: string }[] = [
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
  { value: "system", label: "System" },
];

/** Theme is per browser, so it is available to every role. The lab toggles are admin only. */
export function GeneralTab({ isAdmin, values }: { isAdmin: boolean; values: SettingValues }) {
  const theme = useTheme();
  return (
    <div className="grid gap-4">
      <Panel>
        <PanelHeader
          title="Theme"
          description="Choose the colour scheme for this browser. System follows the operating system."
        />
        <div className="p-4">
          <Segmented
            label="Theme"
            value={theme}
            options={THEME_OPTIONS}
            onChange={(v) => setTheme(v)}
          />
        </div>
      </Panel>

      {isAdmin && (
        <Panel>
          <PanelHeader
            title="Feature laboratory"
            description="Experimental screens. Turning one off hides it for everyone."
          />
          <div className="grid gap-5 p-4">
            <SettingSwitch
              settingKey="ENABLE_MISSION_CONTROL"
              values={values}
              label="Real-time telemetry dashboard"
              description="Mission Control: live telemetry for every model server."
            />
            <Divider />
            <SettingSwitch
              settingKey="ENABLE_CHAT_PLAYGROUND"
              values={values}
              label="Multi-modal chat playground"
              description="Chat screen under Playgrounds."
            />
            <Divider />
            <SettingSwitch
              settingKey="ENABLE_EMBED_PLAYGROUND"
              values={values}
              label="Vector projection lab"
              description="Embedding map and similarity search under Playgrounds."
            />
          </div>
        </Panel>
      )}
    </div>
  );
}
