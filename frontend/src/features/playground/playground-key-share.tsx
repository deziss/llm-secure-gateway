import { Checkbox } from "@/components/ui/field";

/**
 * The "share this key across playground pages" toggle, rendered under a page's
 * own API key input. Turning it on stores the key currently in that field, and
 * the other playground pages start from it until the user enters another key.
 */
export function PlaygroundKeyShare({
  shared,
  onSharingChange,
  disabled,
  className,
}: {
  shared: boolean;
  onSharingChange: (v: boolean) => void;
  disabled?: boolean;
  className?: string;
}) {
  return (
    <div className={className}>
      <Checkbox
        label="Share this key across playground pages"
        checked={shared}
        disabled={disabled}
        onChange={(e) => onSharingChange(e.target.checked)}
      />
      <p className="text-caption text-ink-faint">
        {shared
          ? "This key prefills the other playground pages until you enter another one. Kept for this browser tab only."
          : "Off: each playground page keeps its own key and nothing is stored."}
      </p>
    </div>
  );
}
