import { Menu as BaseMenu } from "@base-ui/react/menu";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { BookOpen, HelpCircle, LogOut, Monitor, Moon, ShieldAlert, Sun } from "lucide-react";
import type { ReactNode } from "react";
import { setTheme, type ThemeChoice, useTheme } from "@/app/theme";
import { logout, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { BrandIcon } from "./nav";

const THEMES: { value: ThemeChoice; label: string; icon: typeof Sun }[] = [
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "system", label: "System", icon: Monitor },
];

function ThemeSwitch() {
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

function UserMenu() {
  const ctx = useUIContext();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const email = ctx.user?.email ?? "";
  const signOut = async () => {
    await logout();
    qc.clear();
    await navigate({ to: "/login" });
  };
  return (
    <BaseMenu.Root>
      <BaseMenu.Trigger className="flex min-h-10 items-center gap-2 rounded-control px-2 text-sm text-ink hover:bg-inset">
        <span className="grid size-7 place-items-center rounded-full bg-accent text-caption font-semibold text-accent-ink">
          {email.slice(0, 1).toUpperCase()}
        </span>
        <span className="hidden max-w-48 truncate sm:inline">{email}</span>
      </BaseMenu.Trigger>
      <BaseMenu.Portal>
        <BaseMenu.Positioner sideOffset={6} align="end">
          <BaseMenu.Popup className="min-w-56 rounded-panel border border-hairline bg-raised p-1 shadow-[0_12px_32px_-8px_rgb(0_0_0/0.4)]">
            <div className="px-3 py-2">
              <p className="truncate text-sm font-medium text-ink">{email}</p>
              <p className="text-caption text-ink-muted capitalize">{ctx.user?.role}</p>
            </div>
            <BaseMenu.Separator className="my-1 h-px bg-hairline" />
            <BaseMenu.Item
              onClick={signOut}
              className="flex min-h-9 cursor-default items-center gap-2 rounded-control px-3 text-sm text-down outline-none data-[highlighted]:bg-down-soft"
            >
              <LogOut className="size-4" aria-hidden />
              Sign out
            </BaseMenu.Item>
          </BaseMenu.Popup>
        </BaseMenu.Positioner>
      </BaseMenu.Portal>
    </BaseMenu.Root>
  );
}

export function Topbar({ menuButton }: { menuButton: ReactNode }) {
  const ctx = useUIContext();
  return (
    <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b border-hairline bg-base/90 px-4 backdrop-blur sm:px-6 lg:px-8">
      {menuButton}
      {/* On mobile the drawer is hidden, so the brand lives in the topbar next to the menu button. */}
      <Link
        to="/"
        className="flex min-w-0 items-center gap-2 font-semibold text-ink lg:hidden"
        aria-label="LLM Gateway home"
      >
        <span className="grid size-7 shrink-0 place-items-center rounded-control bg-accent text-accent-ink">
          <BrandIcon className="size-4" aria-hidden />
        </span>
        <span className="truncate">LLM Gateway</span>
      </Link>
      <div className="flex-1" />
      {ctx.allow_insecure_http && (
        <span
          className="hidden rounded-control border border-hairline bg-inset p-0.5 sm:inline-flex"
          title="ALLOW_INSECURE_HTTP is on: session cookies travel without the Secure flag."
        >
          <span className="inline-flex h-8 items-center gap-1.5 rounded-[calc(var(--radius-control)-2px)] bg-warn-soft px-2.5 text-caption font-medium text-warn">
            <ShieldAlert className="size-3.5 text-warn" aria-hidden />
            Insecure HTTP
          </span>
        </span>
      )}
      <Link
        to="/guides"
        aria-label="Docs & guides"
        title="Docs & guides"
        className="inline-flex rounded-control border border-hairline bg-inset p-0.5 text-ink-muted transition-colors hover:text-ink"
      >
        <span className="inline-flex h-8 items-center gap-1.5 rounded-[calc(var(--radius-control)-2px)] px-2 text-caption font-medium">
          <BookOpen className="size-4" aria-hidden />
          <span className="hidden sm:inline">Docs</span>
        </span>
      </Link>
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
      <ThemeSwitch />
      <UserMenu />
    </header>
  );
}
