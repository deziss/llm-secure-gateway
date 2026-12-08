import { Link } from "@tanstack/react-router";
import { Menu, X } from "lucide-react";
import { type ReactNode, useState } from "react";
import { atLeast, hasCap, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { BrandIcon, NAV, type NavItem } from "./nav";
import { Topbar } from "./topbar";

const itemClass =
  "flex min-h-10 items-center gap-3 rounded-control px-3 text-sm text-ink-muted transition-colors hover:bg-inset hover:text-ink [&_svg]:size-4 [&_svg]:shrink-0";
const activeClass =
  "bg-accent font-semibold text-accent-ink hover:bg-accent hover:text-accent-ink [&_svg]:text-accent-ink";

function NavLink({ item, onNavigate }: { item: NavItem; onNavigate: () => void }) {
  const Icon = item.icon;
  return (
    <Link
      to={item.to}
      className={itemClass}
      activeProps={{ className: activeClass, "aria-current": "page" }}
      activeOptions={{ exact: item.to === "/" || item.to === "/playground" }}
      onClick={onNavigate}
    >
      <Icon aria-hidden />
      {item.label}
    </Link>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const ctx = useUIContext();
  const [open, setOpen] = useState(false);
  const visible = (i: NavItem) =>
    (!i.minRole || atLeast(ctx, i.minRole)) && (!i.cap || hasCap(ctx, i.cap));

  return (
    <div className="min-h-dvh lg:grid lg:grid-cols-[var(--spacing-sidebar)_1fr]">
      <a
        href="#main"
        className="sr-only z-50 rounded-control bg-accent px-3 py-2 text-accent-ink focus:not-sr-only focus:fixed focus:top-2 focus:left-2"
      >
        Skip to content
      </a>
      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex w-sidebar flex-col border-r border-hairline bg-rail transition-transform duration-200 ease-out-expo lg:sticky lg:top-0 lg:h-dvh lg:translate-x-0",
          open ? "translate-x-0" : "-translate-x-full",
        )}
      >
        <div className="flex h-14 items-center justify-between border-b border-hairline px-4">
          <Link to="/" className="flex items-center gap-2 font-semibold text-ink">
            <span className="grid size-7 place-items-center rounded-control bg-accent text-accent-ink">
              <BrandIcon className="size-4" aria-hidden />
            </span>
            LLM Gateway
          </Link>
          <button
            type="button"
            className="grid size-9 place-items-center rounded-control text-ink-muted hover:bg-inset lg:hidden"
            onClick={() => setOpen(false)}
            aria-label="Close menu"
          >
            <X className="size-4" />
          </button>
        </div>
        <nav aria-label="Main" className="flex-1 space-y-4 overflow-y-auto p-3">
          {NAV.map((group) => {
            const items = group.items.filter(visible);
            if (!items.length) return null;
            return (
              <div key={group.label ?? "main"}>
                {group.label && (
                  <p className="px-3 pb-1 text-micro font-medium text-ink-faint">{group.label}</p>
                )}
                <ul className="space-y-0.5">
                  {items.map((item) => (
                    <li key={item.label}>
                      <NavLink item={item} onNavigate={() => setOpen(false)} />
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </nav>
        <p className="border-t border-hairline px-4 py-3 text-micro text-ink-faint">
          v{ctx.version} · {ctx.tier}
        </p>
      </aside>
      {open && (
        <button
          type="button"
          aria-label="Close menu"
          className="fixed inset-0 z-30 bg-black/40 lg:hidden"
          onClick={() => setOpen(false)}
        />
      )}
      <div className="min-w-0">
        <Topbar
          menuButton={
            <button
              type="button"
              className="grid size-10 place-items-center rounded-control text-ink-muted hover:bg-inset lg:hidden"
              onClick={() => setOpen(true)}
              aria-label="Open menu"
              aria-expanded={open}
            >
              <Menu className="size-5" />
            </button>
          }
        />
        <main id="main" className="mx-auto max-w-[1600px] px-4 py-6 sm:px-6 lg:px-8">
          {children}
        </main>
      </div>
    </div>
  );
}
