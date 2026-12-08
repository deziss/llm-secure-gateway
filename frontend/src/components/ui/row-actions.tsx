import { Tooltip } from "@base-ui/react/tooltip";
import type { LucideIcon } from "lucide-react";
import { cn } from "@/lib/cn";
import { Button } from "./button";
import { RowOverflowMenu } from "./row-overflow-menu";

export type RowActionTone = "default" | "danger" | "accent";

export interface RowAction {
  icon: LucideIcon;
  label: string;
  onClick: () => void;
  tone?: RowActionTone;
  loading?: boolean;
  disabled?: boolean;
  hidden?: boolean;
  /** Optional override for tooltip text when disabled/explained. */
  title?: string;
}

const TONE_CLASS: Record<RowActionTone, string> = {
  default: "text-ink-muted hover:bg-inset hover:text-ink",
  accent: "text-ink-muted hover:bg-inset hover:text-accent-fg",
  danger: "text-ink-muted hover:bg-down-soft hover:text-down",
};

function IconActionButton({ action }: { action: RowAction }) {
  const Icon = action.icon;
  const tone = action.tone ?? "default";
  const tip = action.title ?? action.label;

  return (
    <Tooltip.Root>
      <Tooltip.Trigger
        render={
          <Button
            size="icon"
            variant="ghost"
            className={cn("size-8", TONE_CLASS[tone])}
            aria-label={action.label}
            disabled={action.disabled}
            loading={action.loading}
            onClick={action.onClick}
          />
        }
      >
        {!action.loading && <Icon aria-hidden />}
      </Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Positioner sideOffset={6} className="z-50">
          <Tooltip.Popup className="rounded-control border border-hairline bg-raised px-2 py-1 text-micro font-medium text-ink shadow-md">
            {tip}
          </Tooltip.Popup>
        </Tooltip.Positioner>
      </Tooltip.Portal>
    </Tooltip.Root>
  );
}

/**
 * Compact 32px icon row actions with accessible tooltips and hover colours.
 * When 4 or more visible actions are present, keeps the first 2 inline and
 * moves the trailing ones into an overflow menu.
 */
export function RowActions({ actions }: { actions: readonly RowAction[] }) {
  const visible = actions.filter((a) => !a.hidden);
  if (visible.length === 0) return null;

  const useOverflow = visible.length >= 4;
  const inline = useOverflow ? visible.slice(0, 2) : visible;
  const overflow = useOverflow ? visible.slice(2) : [];

  return (
    <Tooltip.Provider delay={250}>
      <div className="flex items-center justify-end gap-0.5">
        {inline.map((action) => (
          <IconActionButton key={action.label} action={action} />
        ))}
        {overflow.length > 0 && <RowOverflowMenu actions={overflow} />}
      </div>
    </Tooltip.Provider>
  );
}
