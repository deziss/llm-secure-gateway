import { cn } from "@/lib/cn";

/** Single-choice button group (range pickers, view toggles). */
export function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
  fullWidth = false,
  className,
}: {
  label: string;
  value: T;
  options: readonly { value: T; label: string }[];
  onChange: (v: T) => void;
  fullWidth?: boolean;
  className?: string;
}) {
  return (
    <fieldset
      className={cn(
        "min-w-0 max-w-full flex-wrap rounded-control border border-hairline bg-inset p-0.5",
        fullWidth ? "flex w-full" : "inline-flex w-fit",
        className,
      )}
    >
      <legend className="sr-only">{label}</legend>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          aria-pressed={value === o.value}
          onClick={() => onChange(o.value)}
          className={cn(
            "h-8 min-w-10 rounded-[calc(var(--radius-control)-2px)] px-2.5 text-caption font-medium whitespace-nowrap transition-colors",
            fullWidth && "flex-1 text-center",
            value === o.value
              ? "bg-accent text-accent-ink hover:bg-accent-hover hover:text-accent-ink"
              : "text-ink-muted hover:text-ink",
          )}
        >
          {o.label}
        </button>
      ))}
    </fieldset>
  );
}
