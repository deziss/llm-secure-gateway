import { Link } from "@tanstack/react-router";
import { BookOpen, Bug, ExternalLink, FileCode2, Gauge, LifeBuoy, Route } from "lucide-react";
import { useState } from "react";
import { setTheme, type ThemeChoice, useTheme } from "@/app/theme";
import { Button } from "@/components/ui/button";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { ThrottleOverrideForm } from "@/features/throttle/throttle-override-form";
import { ThrottleStatusPanel } from "@/features/throttle/throttle-status-panel";
import { SettingSwitch, type SettingValues } from "./controls";
import { Divider } from "./parts";
import { SupportSettingsPanel } from "./support-panel";

const THEME_OPTIONS: { value: ThemeChoice; label: string }[] = [
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
  { value: "system", label: "System" },
];

/** Theme is per browser, so it is available to every role. The lab toggles are admin only. */
export function GeneralTab({ isAdmin, values }: { isAdmin: boolean; values: SettingValues }) {
  const theme = useTheme();
  const [showThrottleStatus, setShowThrottleStatus] = useState(true);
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

      <Panel>
        <PanelHeader
          title="Help, docs & support"
          description="Documentation, API explorers, routing guides, and support links."
        />
        <div className="grid gap-3 p-4 sm:grid-cols-2 lg:grid-cols-3">
          <Link
            to="/guides"
            search={{ tab: "quickstart" }}
            className="flex items-center gap-3 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <BookOpen className="size-4 shrink-0 text-accent-fg" aria-hidden />
            <div className="min-w-0">
              <p className="truncate">Docs & guides</p>
              <p className="truncate text-caption font-normal text-ink-muted">Quickstart & SDKs</p>
            </div>
          </Link>
          <Link
            to="/guides"
            search={{ tab: "api" }}
            className="flex items-center gap-3 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <FileCode2 className="size-4 shrink-0 text-accent-fg" aria-hidden />
            <div className="min-w-0">
              <p className="truncate">API reference</p>
              <p className="truncate text-caption font-normal text-ink-muted">Endpoints & auth</p>
            </div>
          </Link>
          <Link
            to="/guides"
            search={{ tab: "aliases" }}
            className="flex items-center gap-3 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <Route className="size-4 shrink-0 text-accent-fg" aria-hidden />
            <div className="min-w-0">
              <p className="truncate">Virtual models</p>
              <p className="truncate text-caption font-normal text-ink-muted">Aliases & routing</p>
            </div>
          </Link>
          <Link
            to="/guides"
            search={{ tab: "support" }}
            className="flex items-center gap-3 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <LifeBuoy className="size-4 shrink-0 text-accent-fg" aria-hidden />
            <div className="min-w-0">
              <p className="truncate">Support & contact</p>
              <p className="truncate text-caption font-normal text-ink-muted">Help & diagnostics</p>
            </div>
          </Link>
          <a
            href="/docs"
            target="_blank"
            rel="noreferrer"
            className="flex items-center justify-between gap-2 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <div className="min-w-0">
              <p className="truncate">Swagger UI</p>
              <p className="truncate text-caption font-normal text-ink-muted">
                Interactive OpenAPI
              </p>
            </div>
            <ExternalLink className="size-4 shrink-0 text-ink-faint" aria-hidden />
          </a>
          <a
            href="https://github.com/deziss/llm-secure-gateway/issues"
            target="_blank"
            rel="noreferrer"
            className="flex items-center justify-between gap-2 rounded-control border border-hairline bg-inset p-3 text-sm font-medium text-ink transition-colors hover:border-accent/50 hover:bg-raised"
          >
            <div className="flex min-w-0 items-center gap-2.5">
              <Bug className="size-4 shrink-0 text-accent-fg" aria-hidden />
              <div className="min-w-0">
                <p className="truncate">Report an issue</p>
                <p className="truncate text-caption font-normal text-ink-muted">GitHub Issues</p>
              </div>
            </div>
            <ExternalLink className="size-4 shrink-0 text-ink-faint" aria-hidden />
          </a>
        </div>
      </Panel>

      {isAdmin && <SupportSettingsPanel values={values} />}

      {isAdmin && (
        <Panel>
          <PanelHeader
            icon={<Gauge aria-hidden />}
            title="Adaptive throttling & forecasting"
            description="Global pressure thresholds, adaptive concurrency bounds, priority queueing, forecasting, and fallback defaults."
            actions={
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={showThrottleStatus}
                onClick={() => setShowThrottleStatus((v) => !v)}
              >
                {showThrottleStatus ? "Hide live status" : "Show live status"}
              </Button>
            }
          />
          <div className="space-y-5 p-4">
            {showThrottleStatus && (
              <>
                <ThrottleStatusPanel embedded />
                <Divider />
              </>
            )}
            <ThrottleOverrideForm scope="global" />
          </div>
        </Panel>
      )}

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
