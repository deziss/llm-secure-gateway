import { Boxes } from "lucide-react";
import type { ReactNode } from "react";

/** Same card layout as the sign-in page, for the public account pages. */
export function AuthShell({
  title,
  subtitle,
  children,
}: {
  title: string;
  subtitle?: string;
  children: ReactNode;
}) {
  return (
    <main className="grid min-h-dvh place-items-center bg-base px-4 py-12">
      <div className="w-full max-w-sm">
        <div className="mb-8 flex items-center gap-3">
          <span className="grid size-10 place-items-center rounded-panel bg-accent text-accent-ink">
            <Boxes className="size-5" aria-hidden />
          </span>
          <div>
            <h1 className="text-xl font-semibold text-ink">{title}</h1>
            {subtitle && <p className="text-caption text-ink-muted">{subtitle}</p>}
          </div>
        </div>
        {children}
      </div>
    </main>
  );
}

export const authLinkClass = "font-medium text-accent-fg hover:underline";
