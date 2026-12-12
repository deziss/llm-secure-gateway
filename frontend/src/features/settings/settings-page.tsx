import { useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Button } from "@/components/ui/button";
import { Page, PageHeader } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs } from "@/components/ui/tabs";
import { useUIContext } from "@/features/session/api";
import { AccessTab } from "./access-tab";
import { settingsQuery } from "./api";
import { BotsTab } from "./bots-tab";
import { settingValues } from "./controls";
import { GeneralTab } from "./general-tab";
import { LicenseTab } from "./license-tab";
import { type SettingsTab, TAB_LABEL, visibleTabs } from "./logic";
import { CachingTab, ComplianceTab, RoutingTab } from "./runtime-tabs";
import { ScopeTab } from "./scope-tab";
import { SsoTab } from "./sso-tab";

const route = getRouteApi("/_admin/settings");

export function SettingsPage() {
  const ctx = useUIContext();
  const isAdmin = ctx.user?.role === "admin";
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();
  // Managers cannot read settings (admin only); their tabs do not need them.
  const settings = useQuery({ ...settingsQuery, enabled: isAdmin });
  const values = settingValues(settings.data);
  const tabs = visibleTabs(ctx.user?.role);
  const current: SettingsTab = tabs.includes(tab) ? tab : "general";

  return (
    <Page>
      <PageHeader
        title="Settings"
        description="Gateway behaviour, access, scope policy, and plan. Toggles save as you change them."
      />
      <Tabs
        label="Settings sections"
        value={current}
        onValueChange={(t) => navigate({ search: { tab: t }, replace: true })}
        tabs={tabs.map((t) => ({ value: t, label: TAB_LABEL[t] }))}
      />
      <div className="pt-2">
        {isAdmin &&
        settings.isPending &&
        current !== "bots" &&
        current !== "access" &&
        current !== "sso" ? (
          <Panel className="grid gap-2 p-4">
            <Skeleton className="h-10" />
            <Skeleton className="h-24" />
          </Panel>
        ) : isAdmin &&
          settings.isError &&
          current !== "bots" &&
          current !== "access" &&
          current !== "sso" &&
          current !== "license" ? (
          <Panel className="grid place-items-start gap-3 p-4">
            <p className="text-sm">
              Couldn't load settings.{" "}
              {settings.error instanceof Error ? settings.error.message : ""}
            </p>
            <Button onClick={() => settings.refetch()}>Try again</Button>
          </Panel>
        ) : (
          <TabBody tab={current} isAdmin={isAdmin} values={values} ctx={ctx} />
        )}
      </div>
    </Page>
  );
}

function TabBody({
  tab,
  isAdmin,
  values,
  ctx,
}: {
  tab: SettingsTab;
  isAdmin: boolean;
  values: ReturnType<typeof settingValues>;
  ctx: ReturnType<typeof useUIContext>;
}) {
  switch (tab) {
    case "general":
      return <GeneralTab isAdmin={isAdmin} values={values} />;
    case "access":
      return <AccessTab ctx={ctx} isAdmin={isAdmin} values={values} />;
    case "routing":
      return <RoutingTab values={values} />;
    case "caching":
      return <CachingTab values={values} />;
    case "compliance":
      return <ComplianceTab ctx={ctx} values={values} />;
    case "scope":
      return <ScopeTab ctx={ctx} values={values} />;
    case "license":
      return <LicenseTab />;
    case "sso":
      return <SsoTab ctx={ctx} />;
    case "bots":
      return <BotsTab />;
  }
}
