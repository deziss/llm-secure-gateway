import { createFileRoute, Link } from "@tanstack/react-router";
import { HelpCircle, LogIn, Monitor, Moon, Sun } from "lucide-react";
import { z } from "zod";
import { AppShell } from "@/app/shell/app-shell";
import { BrandIcon } from "@/app/shell/nav";
import { setTheme, type ThemeChoice, useTheme } from "@/app/theme";
import { buttonVariants } from "@/components/ui/button";
import { DocsPage } from "@/features/docs/docs-page";
import { uiContextQuery, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";

const search = z.object({
  tab: z
    .enum(["quickstart", "api", "aliases", "guidelines", "support"])
    .catch("quickstart")
    .default("quickstart"),
});

const THEMES: { value: ThemeChoice; label: string; icon: typeof Sun }[] = [
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "system", label: "System", icon: Monitor },
];

export const Route = createFileRoute("/guides")({
  validateSearch: search,
  beforeLoad: async ({ context }) => {
    await context.queryClient.ensureQueryData(uiContextQuery);
  },
  component: PublicOrAppGuides,
});

function PublicThemeSwitch() {
  const theme = useTheme();
  return (
    <fieldset className="flex rounded-control border border-hairline bg-inset p-0.5">
      <legend className="sr-only">Theme</legend>
      {THEMES.map(({ value, label, icon: Icon }) => (
        <button
          key={value}
          type="button"
          aria-pressed={theme === value}
          title={label}
          onClick={() => setTheme(value)}
          className={cn(
            "grid size-8 place-items-center rounded-[calc(var(--radius-control)-2px)] text-ink-muted transition-colors hover:text-ink",
            theme === value && "bg-raised text-accent-fg",
          )}
        >
          <Icon className="size-4" aria-hidden />
          <span className="sr-only">{label}</span>
        </button>
      ))}
    </fieldset>
  );
}

function PublicOrAppGuides() {
  const ctx = useUIContext();
  if (ctx.user) {
    return (
      <AppShell>
        <DocsPage isAuthenticated />
      </AppShell>
    );
  }
  return (
    <div className="min-h-dvh bg-base text-ink">
      <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b border-hairline bg-base/90 px-4 backdrop-blur sm:px-6 lg:px-8">
        <Link
          to="/guides"
          className="flex min-w-0 items-center gap-2 font-semibold text-ink"
          aria-label="LLM Gateway docs"
        >
          <span className="grid size-7 shrink-0 place-items-center rounded-control bg-accent text-accent-ink">
            <BrandIcon className="size-4" aria-hidden />
          </span>
          <span className="truncate">LLM Gateway</span>
        </Link>
        <span className="hidden rounded-control border border-hairline bg-inset px-2 py-0.5 text-caption text-ink-muted sm:inline">
          Docs & guides
        </span>
        <div className="flex-1" />
        <Link
          to="/guides"
          search={{ tab: "support" }}
          aria-label="Help & support"
          title="Help & support"
          className="inline-flex rounded-control border border-hairline bg-inset p-0.5 text-ink-muted transition-colors hover:text-ink"
        >
          <span className="grid size-8 place-items-center rounded-[calc(var(--radius-control)-2px)]">
            <HelpCircle className="size-4" aria-hidden />
          </span>
        </Link>
        <PublicThemeSwitch />
        <Link
          to="/login"
          search={{ next: "/guides" }}
          className={cn(buttonVariants({ variant: "primary", size: "sm" }))}
        >
          <LogIn aria-hidden />
          Sign in
        </Link>
      </header>
      <main id="main" className="mx-auto max-w-6xl">
        <DocsPage isAuthenticated={false} />
      </main>
    </div>
  );
}
