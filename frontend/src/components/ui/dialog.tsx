import { Dialog as D } from "@base-ui/react/dialog";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

const sizes = { sm: "max-w-md", md: "max-w-xl", lg: "max-w-3xl", xl: "max-w-5xl" } as const;

/**
 * The one modal. Controlled: pass `open` + `onOpenChange`.
 * Put form fields in `children` and actions in `footer`.
 */
export function Dialog({
  open,
  onOpenChange,
  title,
  description,
  children,
  footer,
  size = "md",
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  size?: keyof typeof sizes;
}) {
  return (
    <D.Root open={open} onOpenChange={(o) => onOpenChange(o)}>
      <D.Portal>
        <D.Backdrop className="fixed inset-0 z-50 bg-black/50 transition-opacity duration-150 data-[ending-style]:opacity-0 data-[starting-style]:opacity-0" />
        <D.Popup
          className={cn(
            "fixed top-1/2 left-1/2 z-50 flex max-h-[calc(100dvh-2rem)] w-[calc(100vw-2rem)] -translate-x-1/2 -translate-y-1/2 flex-col rounded-panel border border-hairline bg-raised text-ink shadow-2xl",
            "transition-[opacity,transform] duration-150 ease-out-expo data-[ending-style]:scale-[0.98] data-[ending-style]:opacity-0 data-[starting-style]:scale-[0.98] data-[starting-style]:opacity-0",
            sizes[size],
          )}
        >
          <header className="flex items-start justify-between gap-4 border-b border-hairline px-5 py-4">
            <div className="min-w-0">
              <D.Title className="text-[1rem] leading-6 font-semibold text-ink">{title}</D.Title>
              {description && (
                <D.Description className="mt-0.5 text-caption text-ink-muted">
                  {description}
                </D.Description>
              )}
            </div>
            <D.Close
              aria-label="Close"
              className="grid size-8 shrink-0 place-items-center rounded-control text-ink-muted hover:bg-inset hover:text-ink"
            >
              <X className="size-4" />
            </D.Close>
          </header>
          {children && <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">{children}</div>}
          {footer && (
            <footer className="flex flex-wrap justify-end gap-2 border-t border-hairline px-5 py-3">
              {footer}
            </footer>
          )}
        </D.Popup>
      </D.Portal>
    </D.Root>
  );
}
