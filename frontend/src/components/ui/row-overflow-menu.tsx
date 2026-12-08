import { Menu } from "@base-ui/react/menu";
import { Loader2, MoreHorizontal } from "lucide-react";
import { cn } from "@/lib/cn";
import { Button } from "./button";
import type { RowAction, RowActionTone } from "./row-actions";

const MENU_TONE: Record<RowActionTone, string> = {
  default: "text-ink hover:bg-inset data-[highlighted]:bg-inset",
  accent: "text-accent-fg hover:bg-inset data-[highlighted]:bg-inset",
  danger: "text-down hover:bg-down-soft data-[highlighted]:bg-down-soft",
};

export function RowOverflowMenu({ actions }: { actions: RowAction[] }) {
  return (
    <Menu.Root>
      <Menu.Trigger
        render={
          <Button
            size="icon"
            variant="ghost"
            className="size-8 text-ink-muted hover:bg-inset hover:text-ink"
            aria-label="More actions"
          />
        }
      >
        <MoreHorizontal aria-hidden />
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Positioner align="end" sideOffset={4} className="z-50">
          <Menu.Popup className="min-w-44 rounded-panel border border-hairline bg-raised p-1 text-sm shadow-lg outline-none">
            {actions.map((a) => {
              const Icon = a.icon;
              const tone = a.tone ?? "default";
              return (
                <Menu.Item
                  key={a.label}
                  disabled={a.disabled || a.loading}
                  onClick={() => a.onClick()}
                  className={cn(
                    "flex cursor-pointer items-center gap-2 rounded-control px-2.5 py-1.5 text-caption font-medium outline-none transition-colors data-[disabled]:pointer-events-none data-[disabled]:opacity-50",
                    MENU_TONE[tone],
                  )}
                >
                  {a.loading ? (
                    <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden />
                  ) : (
                    <Icon className="size-3.5 shrink-0" aria-hidden />
                  )}
                  <span>{a.label}</span>
                </Menu.Item>
              );
            })}
          </Menu.Popup>
        </Menu.Positioner>
      </Menu.Portal>
    </Menu.Root>
  );
}
