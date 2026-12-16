import { Select as BaseSelect } from "@base-ui/react/select";
import { Switch as S } from "@base-ui/react/switch";
import { Check, ChevronDown } from "lucide-react";
import {
  type ChangeEvent,
  Children,
  Fragment,
  isValidElement,
  type ReactElement,
  type ReactNode,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
  useId,
  useMemo,
} from "react";
import { cn } from "@/lib/cn";
import { FieldError, Label } from "./input";

/**
 * Label + control + hint + error. The control gets `id`, `aria-invalid`
 * and `aria-describedby` through the render prop.
 */
export function Field({
  label,
  hint,
  error,
  className,
  children,
}: {
  label: ReactNode;
  hint?: ReactNode;
  error?: string;
  className?: string;
  children: (p: { id: string; "aria-invalid"?: true; "aria-describedby"?: string }) => ReactNode;
}) {
  const id = useId();
  const hintId = `${id}-hint`;
  const errId = `${id}-err`;
  const described = [hint ? hintId : null, error ? errId : null].filter(Boolean).join(" ");
  return (
    // content-start: stretched in a multi-column grid, the label/control rows would
    // otherwise absorb the leftover space and push the next control down.
    <div className={cn("grid content-start gap-1.5", className)}>
      <Label htmlFor={id}>{label}</Label>
      {children({
        id,
        "aria-invalid": error ? true : undefined,
        "aria-describedby": described || undefined,
      })}
      {hint && !error && (
        <p id={hintId} className="text-caption text-ink-faint">
          {hint}
        </p>
      )}
      <FieldError id={errId}>{error}</FieldError>
    </div>
  );
}

/**
 * Puts a control without a label (a row's button) on the same line as the
 * inputs of labelled Fields beside it, in a row aligned with `items-start`.
 * A hint or error under one Field then no longer shifts the others.
 */
export function FieldAction({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div className={cn("grid content-start gap-1.5", className)}>
      <span aria-hidden className="hidden select-none text-caption font-medium sm:block">
        &nbsp;
      </span>
      {children}
    </div>
  );
}

const control =
  "w-full rounded-control border border-hairline bg-inset px-3 text-sm text-ink placeholder:text-ink-faint transition-colors focus-visible:border-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 aria-invalid:border-down disabled:opacity-50";

interface ParsedOption {
  kind: "option";
  value: string;
  label: ReactNode;
  disabled?: boolean;
}

interface ParsedGroup {
  kind: "group";
  label: ReactNode;
  options: ParsedOption[];
}

type ParsedNode = ParsedOption | ParsedGroup;

function parseOptionNodes(children: ReactNode): {
  entries: ParsedNode[];
  items: { value: string; label: ReactNode }[];
} {
  const entries: ParsedNode[] = [];
  const items: { value: string; label: ReactNode }[] = [];

  function visitOption(
    el: ReactElement<{ value?: string | number; disabled?: boolean; children?: ReactNode }>,
  ): ParsedOption {
    const label = el.props.children ?? "";
    const value =
      el.props.value !== undefined
        ? String(el.props.value)
        : typeof label === "string" || typeof label === "number"
          ? String(label)
          : "";
    const opt: ParsedOption = { kind: "option", value, label, disabled: el.props.disabled };
    items.push({ value, label });
    return opt;
  }

  function walk(node: ReactNode) {
    for (const child of Children.toArray(node)) {
      if (!isValidElement(child)) continue;
      if (child.type === Fragment) {
        walk((child.props as { children?: ReactNode }).children);
      } else if (child.type === "option") {
        entries.push(
          visitOption(
            child as ReactElement<{
              value?: string | number;
              disabled?: boolean;
              children?: ReactNode;
            }>,
          ),
        );
      } else if (child.type === "optgroup") {
        const gProps = child.props as { label?: ReactNode; children?: ReactNode };
        const groupOpts: ParsedOption[] = [];
        for (const sub of Children.toArray(gProps.children)) {
          if (isValidElement(sub) && sub.type === "option") {
            groupOpts.push(
              visitOption(
                sub as ReactElement<{
                  value?: string | number;
                  disabled?: boolean;
                  children?: ReactNode;
                }>,
              ),
            );
          }
        }
        entries.push({ kind: "group", label: gProps.label ?? "", options: groupOpts });
      }
    }
  }

  walk(children);
  return { entries, items };
}

function SelectItemRow({ opt }: { opt: ParsedOption }) {
  return (
    <BaseSelect.Item
      value={opt.value}
      disabled={opt.disabled}
      className="flex min-h-8 cursor-default items-center justify-between gap-2 rounded-control px-2.5 py-1.5 text-sm text-ink outline-none select-none data-[disabled]:opacity-50 data-[highlighted]:bg-accent-soft data-[highlighted]:text-accent-fg data-[selected]:bg-accent-soft/60 data-[selected]:font-semibold data-[selected]:text-accent-fg"
    >
      <BaseSelect.ItemText className="truncate">{opt.label}</BaseSelect.ItemText>
      <BaseSelect.ItemIndicator>
        <Check className="size-3.5 shrink-0 text-accent-fg" aria-hidden />
      </BaseSelect.ItemIndicator>
    </BaseSelect.Item>
  );
}

export function Select({
  className,
  children,
  value,
  defaultValue,
  onChange,
  disabled,
  required,
  name,
  id,
  title,
  "aria-label": ariaLabel,
  "aria-invalid": ariaInvalid,
  "aria-describedby": ariaDescribedBy,
}: SelectHTMLAttributes<HTMLSelectElement>) {
  const { entries, items } = useMemo(() => parseOptionNodes(children), [children]);
  const rawVal = value !== undefined ? String(value) : undefined;
  const resolvedValue =
    rawVal !== undefined
      ? items.some((i) => i.value === rawVal)
        ? rawVal
        : items[0]?.value
      : undefined;
  const resolvedDefault =
    rawVal === undefined
      ? defaultValue !== undefined
        ? String(defaultValue)
        : items[0]?.value
      : undefined;

  return (
    <BaseSelect.Root
      name={name}
      value={resolvedValue}
      defaultValue={resolvedDefault}
      items={items}
      modal={false}
      disabled={disabled}
      required={required}
      onValueChange={(next) => {
        if (!onChange) return;
        const val = next == null ? "" : String(next);
        onChange({
          target: { value: val, name: name ?? "", id: id ?? "" },
          currentTarget: { value: val, name: name ?? "", id: id ?? "" },
        } as ChangeEvent<HTMLSelectElement>);
      }}
    >
      <BaseSelect.Trigger
        id={id}
        aria-label={ariaLabel}
        aria-invalid={ariaInvalid}
        aria-describedby={ariaDescribedBy}
        title={title}
        className={cn(
          control,
          "inline-flex h-9 items-center justify-between gap-2 text-left select-none",
          className,
        )}
      >
        <BaseSelect.Value className="min-w-0 flex-1 truncate" />
        <BaseSelect.Icon className="shrink-0 text-ink-muted">
          <ChevronDown className="size-4" aria-hidden />
        </BaseSelect.Icon>
      </BaseSelect.Trigger>
      <BaseSelect.Portal>
        <BaseSelect.Positioner sideOffset={4} alignItemWithTrigger={false} className="z-[60]">
          <BaseSelect.Popup className="max-h-72 min-w-[var(--anchor-width)] overflow-y-auto rounded-panel border border-hairline bg-raised p-1 text-ink shadow-[0_12px_32px_-8px_rgb(0_0_0/0.4)] outline-none">
            <BaseSelect.List>
              {entries.map((entry, idx) =>
                entry.kind === "group" ? (
                  // biome-ignore lint/suspicious/noArrayIndexKey: static option group order
                  <BaseSelect.Group key={`g-${idx}`} className="py-1">
                    <BaseSelect.GroupLabel className="px-2.5 py-1 text-micro font-semibold uppercase tracking-wider text-ink-faint">
                      {entry.label}
                    </BaseSelect.GroupLabel>
                    {entry.options.map((opt, j) => (
                      // biome-ignore lint/suspicious/noArrayIndexKey: unique within group even for duplicate labels
                      <SelectItemRow key={`${opt.value}-${j}`} opt={opt} />
                    ))}
                  </BaseSelect.Group>
                ) : (
                  // biome-ignore lint/suspicious/noArrayIndexKey: unique within list
                  <SelectItemRow key={`${entry.value}-${idx}`} opt={entry} />
                ),
              )}
            </BaseSelect.List>
          </BaseSelect.Popup>
        </BaseSelect.Positioner>
      </BaseSelect.Portal>
    </BaseSelect.Root>
  );
}

export function Textarea({ className, ...props }: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea className={cn(control, "min-h-24 py-2", className)} {...props} />;
}

/** On/off setting. Always pair with a visible label. */
export function Switch({
  checked,
  onCheckedChange,
  label,
  description,
  disabled,
}: {
  checked: boolean;
  onCheckedChange: (v: boolean) => void;
  label: ReactNode;
  description?: ReactNode;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <div className="flex items-start justify-between gap-4">
      <div className="min-w-0">
        <label htmlFor={id} className="text-sm font-medium text-ink">
          {label}
        </label>
        {description && <p className="text-caption text-ink-muted">{description}</p>}
      </div>
      <S.Root
        id={id}
        checked={checked}
        onCheckedChange={(v) => onCheckedChange(v)}
        disabled={disabled}
        className="relative inline-flex h-6 w-10 shrink-0 cursor-pointer items-center rounded-full border border-hairline bg-inset transition-colors data-[checked]:border-accent data-[checked]:bg-accent data-[disabled]:cursor-not-allowed data-[disabled]:opacity-50"
      >
        <S.Thumb className="block size-4 translate-x-1 rounded-full bg-ink-muted transition-transform duration-150 ease-out-expo data-[checked]:translate-x-5 data-[checked]:bg-accent-ink" />
      </S.Root>
    </div>
  );
}

export function Checkbox({
  label,
  className,
  ...props
}: Omit<React.InputHTMLAttributes<HTMLInputElement>, "type"> & { label: ReactNode }) {
  return (
    <label className={cn("inline-flex min-h-8 items-center gap-2 text-sm text-ink", className)}>
      <input type="checkbox" className="size-4 accent-[var(--color-accent)]" {...props} />
      {label}
    </label>
  );
}
