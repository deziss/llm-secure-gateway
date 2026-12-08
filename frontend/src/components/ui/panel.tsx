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
    <header className="flex items-start justify-between gap-4 border-b border-hairline px-4 py-3">
      <div className="min-w-0">
        <h2 className="flex items-center gap-2 text-[1rem] leading-6 font-semibold text-ink [&_svg]:size-4 [&_svg]:text-accent-fg">
          {icon}
          {title}
        </h2>
        {description && <p className="mt-0.5 text-caption text-ink-muted">{description}</p>}
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </header>
  );
}
