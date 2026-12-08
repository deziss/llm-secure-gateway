import { cn } from "@/lib/cn";

/** Single-choice button group (range pickers, view toggles). */
export function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  options: readonly { value: T; label: string }[];
  onChange: (v: T) => void;
}) {
  return (
    <fieldset className="inline-flex rounded-control border border-hairline bg-inset p-0.5">
      <legend className="sr-only">{label}</legend>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          aria-pressed={value === o.value}
          onClick={() => onChange(o.value)}
          className={cn(
            "h-8 min-w-10 rounded-[calc(var(--radius-control)-2px)] px-2.5 text-caption font-medium text-ink-muted transition-colors hover:text-ink",
            value === o.value && "bg-accent text-accent-ink hover:text-accent-ink",
          )}
        >
          {o.label}
        </button>
      ))}
    </fieldset>
  );
}
