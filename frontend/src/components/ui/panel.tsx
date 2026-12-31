import type { HTMLAttributes, ReactNode } from "react";
import { cn } from "@/lib/cn";

/** The one container: a raised surface with a hairline border. Never nest panels. */
export function Panel({ className, ...props }: HTMLAttributes<HTMLElement>) {
  return <section className={cn("min-w-0 rounded-panel bg-raised", className)} {...props} />;
}

export function PanelHeader({
  title,
  description,
  icon,
  actions,
}: {
  title: ReactNode;
  description?: ReactNode;
  icon?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 border-b border-hairline px-4 py-3">
      {/* A small basis: actions move to their own line only when they do not fit. */}
      <div className="min-w-0 flex-1 basis-48">
        <h2 className="flex items-center gap-2 text-[1rem] leading-6 font-semibold text-ink [&_svg]:size-4 [&_svg]:text-accent-fg">
          {icon}
          {title}
        </h2>
        {description && <p className="mt-0.5 text-caption text-ink-muted">{description}</p>}
      </div>
      {actions && <div className="flex max-w-full flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}
