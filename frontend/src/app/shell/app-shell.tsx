import { Link, useMatchRoute } from "@tanstack/react-router";
import { ChevronDown, ChevronRight, Menu, PanelLeftClose, PanelLeftOpen, X } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { ProBadge } from "@/features/observability/pro-gate";
import { atLeast, hasCap, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { BrandIcon, NAV, type NavGroup, type NavItem } from "./nav";
import { Topbar } from "./topbar";

const baseItemClass =
  "group flex min-h-10 items-center gap-3 rounded-control px-3 text-sm transition-colors [&_svg]:size-4 [&_svg]:shrink-0";
const inactiveItemClass =
  "text-ink-muted hover:bg-inset hover:text-ink [&_svg]:text-ink-muted group-hover:[&_svg]:text-ink";
const activeItemClass =
  "bg-accent font-semibold text-accent-ink [&_svg]:text-accent-ink hover:bg-accent-hover hover:text-accent-ink";

const COLLAPSE_KEY = "nav.collapsed";
/** Tailwind's `lg`: from here the sidebar is part of the page, below it is a drawer. */
const DESKTOP_QUERY = "(min-width: 64rem)";

function useIsDesktop(): boolean {
  const [desktop, setDesktop] = useState(
    () => typeof window.matchMedia !== "function" || window.matchMedia(DESKTOP_QUERY).matches,
  );
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const media = window.matchMedia(DESKTOP_QUERY);
    const update = () => setDesktop(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return desktop;
}

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === "1";
  } catch {
    return false;
  }
}

function NavLink({
  item,
  onNavigate,
  collapsed,
}: {
  item: NavItem;
  onNavigate: () => void;
  collapsed: boolean;
}) {
  const Icon = item.icon;
  const ctx = useUIContext();
  const matchRoute = useMatchRoute();
  const exact = item.to === "/" || item.to === "/playground";
  const isActive = Boolean(matchRoute({ to: item.to, fuzzy: !exact }));
  const proOnly = Boolean(item.proCap) && !hasCap(ctx, item.proCap as string);
  return (
    <Link
      to={item.to}
      className={cn(
        baseItemClass,
        collapsed && "lg:justify-center lg:px-0",
        isActive ? activeItemClass : inactiveItemClass,
      )}
      aria-current={isActive ? "page" : undefined}
      aria-label={collapsed ? item.label : undefined}
      title={collapsed ? item.label : undefined}
      onClick={onNavigate}
    >
      <Icon aria-hidden />
      <span className={cn(collapsed && "lg:hidden")}>{item.label}</span>
      {proOnly && <ProBadge className={cn("ml-auto", collapsed && "lg:hidden")} />}
    </Link>
  );
}

function readGroupOpen(label: string, defaultOpen: boolean): boolean {
  try {
    const raw = localStorage.getItem(`nav.group.${label}`);
    if (raw === "1") return true;
    if (raw === "0") return false;
  } catch {
    /* ignore storage errors */
  }
  return defaultOpen;
}

function CollapsibleNavGroup({
  group,
  items,
  collapsed,
  onNavigate,
}: {
  group: NavGroup;
  items: NavItem[];
  collapsed: boolean;
  onNavigate: () => void;
}) {
  const matchRoute = useMatchRoute();
  const hasActiveChild = items.some((i) =>
    Boolean(matchRoute({ to: i.to, fuzzy: !(i.to === "/" || i.to === "/playground") })),
  );
  const label = group.label ?? "Group";
  const [groupOpen, setGroupOpen] = useState(() => readGroupOpen(label, hasActiveChild));
  const expanded = collapsed || hasActiveChild || groupOpen;

  const toggle = () => {
    setGroupOpen((prev) => {
      const next = !prev;
      try {
        localStorage.setItem(`nav.group.${label}`, next ? "1" : "0");
      } catch {
        /* ignore storage errors */
      }
      return next;
    });
  };

  return (
    <div>
      {!collapsed && group.label && (
        <button
          type="button"
          onClick={toggle}
          aria-expanded={expanded}
          className="flex w-full items-center justify-between rounded-control px-3 py-1.5 text-micro font-medium text-ink-faint transition-colors hover:bg-inset hover:text-ink"
        >
          <span>{group.label}</span>
          {expanded ? (
            <ChevronDown className="size-3.5 shrink-0" aria-hidden />
          ) : (
            <ChevronRight className="size-3.5 shrink-0" aria-hidden />
          )}
        </button>
      )}
      {expanded && (
        <ul className="mt-0.5 space-y-0.5">
          {items.map((item) => (
            <li key={item.label}>
              <NavLink item={item} onNavigate={onNavigate} collapsed={collapsed} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const ctx = useUIContext();
  const [open, setOpen] = useState(false);
  const [railCollapsed, setCollapsed] = useState(readCollapsed);
  const desktop = useIsDesktop();
  // The icon-only rail is a desktop layout; the drawer always shows labels.
  const collapsed = desktop && railCollapsed;
  const drawerOpen = open && !desktop;
  const menuRef = useRef<HTMLButtonElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!drawerOpen) return;
    const menuButton = menuRef.current;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = overflow;
      window.removeEventListener("keydown", onKey);
      menuButton?.focus();
    };
  }, [drawerOpen]);

  const toggleCollapsed = () =>
    setCollapsed((c) => {
      try {
        localStorage.setItem(COLLAPSE_KEY, c ? "0" : "1");
      } catch {
        /* private mode: keep the in-memory choice only */
      }
      return !c;
    });
  const visible = (i: NavItem) =>
    (!i.minRole || atLeast(ctx, i.minRole)) && (!i.cap || hasCap(ctx, i.cap));

  return (
    <div
      className={cn(
        "min-h-dvh lg:grid",
        collapsed
          ? "lg:grid-cols-[var(--spacing-sidebar-rail)_1fr]"
          : "lg:grid-cols-[var(--spacing-sidebar)_1fr]",
      )}
    >
      <a
        href="#main"
        className="sr-only z-50 rounded-control bg-accent px-3 py-2 text-accent-ink focus:not-sr-only focus:fixed focus:top-2 focus:left-2"
      >
        Skip to content
      </a>
      <aside
        // Off-screen links must not take keyboard focus.
        inert={!desktop && !open}
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex max-w-[85vw] flex-col border-r border-hairline bg-rail transition-transform duration-200 ease-out-expo lg:sticky lg:top-0 lg:h-dvh lg:translate-x-0",
          collapsed ? "lg:w-sidebar-rail" : "lg:w-sidebar",
          "w-sidebar",
          open ? "translate-x-0" : "-translate-x-full",
        )}
      >
        <div
          className={cn(
            "flex h-14 items-center border-b border-hairline px-4",
            collapsed ? "justify-center px-2" : "justify-between",
          )}
        >
          <Link
            to="/"
            className="flex min-w-0 items-center gap-2 font-semibold text-ink"
            aria-label="LLM Gateway home"
          >
            <span className="grid size-7 shrink-0 place-items-center rounded-control bg-accent text-accent-ink">
              <BrandIcon className="size-4" aria-hidden />
            </span>
            <span className={cn("truncate", collapsed && "lg:hidden")}>LLM Gateway</span>
          </Link>
          <button
            type="button"
            ref={closeRef}
            className="grid size-10 shrink-0 place-items-center rounded-control text-ink-muted hover:bg-inset lg:hidden"
            onClick={() => setOpen(false)}
            aria-label="Close menu"
          >
            <X className="size-4" />
          </button>
        </div>
        <nav
          aria-label="Main"
          className={cn(
            "min-h-0 flex-1 overflow-y-auto overscroll-contain",
            collapsed ? "space-y-2 p-2" : "space-y-4 p-3",
          )}
        >
          {NAV.map((group) => {
            const items = group.items.filter(visible);
            if (!items.length) return null;
            if (group.collapsible) {
              return (
                <CollapsibleNavGroup
                  key={group.label ?? "main"}
                  group={group}
                  items={items}
                  collapsed={collapsed}
                  onNavigate={() => setOpen(false)}
                />
              );
            }
            return (
              <div key={group.label ?? "main"}>
                {!collapsed && group.label && (
                  <p className="px-3 pb-1 text-micro font-medium text-ink-faint">{group.label}</p>
                )}
                <ul className="space-y-0.5">
                  {items.map((item) => (
                    <li key={item.label}>
                      <NavLink
                        item={item}
                        onNavigate={() => setOpen(false)}
                        collapsed={collapsed}
                      />
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </nav>
        <p
          className={cn(
            "border-t border-hairline px-4 py-3 text-micro text-ink-faint",
            collapsed && "lg:truncate lg:px-2 lg:text-center",
          )}
        >
          <span className={cn(collapsed && "lg:hidden")}>
            v{ctx.version} · {ctx.tier}
          </span>
          <span className={cn("hidden", collapsed && "lg:inline")}>v{ctx.version}</span>
        </p>
      </aside>
      {drawerOpen && (
        <button
          type="button"
          aria-label="Close menu"
          tabIndex={-1}
          className="fixed inset-0 z-30 bg-black/40 lg:hidden"
          onClick={() => setOpen(false)}
        />
      )}
      <div className="min-w-0">
        <Topbar
          menuButton={
            <>
              <button
                type="button"
                ref={menuRef}
                className="grid size-10 place-items-center rounded-control text-ink-muted hover:bg-inset lg:hidden"
                onClick={() => setOpen(true)}
                aria-label="Open menu"
                aria-expanded={drawerOpen}
              >
                <Menu className="size-5" />
              </button>
              <button
                type="button"
                className="hidden size-10 place-items-center rounded-control text-ink-muted hover:bg-inset lg:grid"
                onClick={toggleCollapsed}
                aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
                aria-expanded={!collapsed}
                title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
              >
                {collapsed ? (
                  <PanelLeftOpen className="size-5" />
                ) : (
                  <PanelLeftClose className="size-5" />
                )}
              </button>
            </>
          }
        />
        <main id="main" className="mx-auto max-w-[1600px] px-4 py-6 sm:px-6 lg:px-8">
          {children}
        </main>
      </div>
    </div>
  );
}
