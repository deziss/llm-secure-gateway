import { getRouteApi, Link } from "@tanstack/react-router";
import { ExternalLink, Play } from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { Page, PageHeader } from "@/components/ui/page";
import { Tabs } from "@/components/ui/tabs";
import { cn } from "@/lib/cn";
import { AliasesTab } from "./tab-aliases";
import { ApiTab } from "./tab-api";
import { GuidelinesTab } from "./tab-guidelines";
import { QuickstartTab } from "./tab-quickstart";
import { SupportTab } from "./tab-support";

export type DocsTab = "quickstart" | "api" | "aliases" | "guidelines" | "support";

const DOCS_TABS: readonly { value: DocsTab; label: string }[] = [
  { value: "quickstart", label: "Quickstart" },
  { value: "api", label: "API reference" },
  { value: "aliases", label: "Virtual models & routing" },
  { value: "guidelines", label: "Guidelines" },
  { value: "support", label: "Support & contact" },
];

const route = getRouteApi("/guides");

export function DocsPage({ isAuthenticated = true }: { isAuthenticated?: boolean }) {
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();
  const current: DocsTab =
    tab === "api" || tab === "aliases" || tab === "guidelines" || tab === "support"
      ? tab
      : "quickstart";

  return (
    <Page>
      <PageHeader
        title="Docs & guides"
        description="Quickstart snippets, endpoint reference, virtual model routing, and operational guidelines."
        actions={
          <>
            {isAuthenticated && (
              <Link
                to="/playground"
                className={cn(buttonVariants({ variant: "primary", size: "sm" }))}
              >
                <Play aria-hidden />
                Playground
              </Link>
            )}
            <a
              href="/docs"
              target="_blank"
              rel="noreferrer"
              className={cn(buttonVariants({ variant: "secondary", size: "sm" }))}
            >
              Swagger UI
              <ExternalLink aria-hidden />
            </a>
          </>
        }
      />
      <Tabs
        label="Documentation sections"
        value={current}
        onValueChange={(next) => navigate({ search: { tab: next }, replace: true })}
        tabs={DOCS_TABS}
      />
      <div className="pt-2">
        {current === "quickstart" && <QuickstartTab />}
        {current === "api" && <ApiTab />}
        {current === "aliases" && <AliasesTab />}
        {current === "guidelines" && <GuidelinesTab />}
        {current === "support" && <SupportTab isAuthenticated={isAuthenticated} />}
      </div>
    </Page>
  );
}
