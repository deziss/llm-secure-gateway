import { Tabs as T } from "@base-ui/react/tabs";
import { type ReactNode, useEffect, useRef } from "react";
import { cn } from "@/lib/cn";

/** Underlined tab strip, same look as the fleet board tabs. */
export function Tabs<V extends string>({
  value,
  onValueChange,
  tabs,
  label,
  className,
}: {
  value: V;
  onValueChange: (v: V) => void;
  tabs: readonly { value: V; label: ReactNode; count?: number }[];
  label: string;
  className?: string;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  // On a narrow screen the strip scrolls: keep the selected tab fully in view, also on a deep link.
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs when the selection changes
  useEffect(() => {
    const list = listRef.current;
    const tab =
      list?.querySelectorAll<HTMLElement>('[role="tab"]')[tabs.findIndex((t) => t.value === value)];
    if (!list || !tab) return;
    const box = list.getBoundingClientRect();
    const rect = tab.getBoundingClientRect();
    if (rect.left < box.left) list.scrollLeft -= box.left - rect.left;
    else if (rect.right > box.right) list.scrollLeft += rect.right - box.right;
  }, [value]);
  return (
    <T.Root value={value} onValueChange={(v) => onValueChange(v as V)} className={className}>
      <T.List
        ref={listRef}
        aria-label={label}
        className="relative flex gap-1 overflow-x-auto overflow-y-hidden border-b [scrollbar-width:none] [&::-webkit-scrollbar]:hidden border-hairline"
      >
        {tabs.map((t) => (
          <T.Tab
            key={t.value}
            value={t.value}
            className={cn(
              "relative -mb-px inline-flex h-9 shrink-0 items-center gap-1.5 rounded-t-control border-b-2 border-transparent px-3.5 text-sm font-medium text-ink-muted transition-colors hover:bg-inset hover:text-ink",
              "data-[selected]:border-accent data-[selected]:bg-accent-soft data-[selected]:font-semibold data-[selected]:text-accent-fg data-[selected]:hover:border-accent data-[selected]:hover:bg-accent-soft data-[selected]:hover:text-accent-fg",
              "aria-selected:border-accent aria-selected:bg-accent-soft aria-selected:font-semibold aria-selected:text-accent-fg",
            )}
          >
            {t.label}
            {t.count !== undefined && <span className="readout font-normal">{t.count}</span>}
          </T.Tab>
        ))}
      </T.List>
    </T.Root>
  );
}
