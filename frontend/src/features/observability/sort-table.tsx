import { ArrowDown, ArrowUp } from "lucide-react";
import { type ReactNode, useMemo, useState } from "react";
import { Input } from "@/components/ui/input";
import { EmptyState } from "@/components/ui/page";
import { cn } from "@/lib/cn";

export interface SortColumn<T> {
  id: string;
  header: ReactNode;
  cell: (row: T) => ReactNode;
  /** Present = sortable. */
  value?: (row: T) => number | string | null | undefined;
  align?: "left" | "right";
}

type Sort = { id: string; desc: boolean };

/** Sort state survives reloads: stored in localStorage under `storageKey`. */
function loadSort(key: string, fallback: Sort): Sort {
  try {
    const v = JSON.parse(localStorage.getItem(key) ?? "null") as Sort | null;
    return v && typeof v.id === "string" && typeof v.desc === "boolean" ? v : fallback;
  } catch {
    return fallback;
  }
}

/** Plain sortable table for the observability tabs that need saved sort order. */
export function SortTable<T>({
  caption,
  rows,
  columns,
  rowKey,
  storageKey,
  initialSort,
  searchText,
  onRowClick,
  empty,
  toolbar,
}: {
  caption: string;
  rows: readonly T[] | undefined;
  columns: SortColumn<T>[];
  rowKey: (row: T) => string;
  storageKey: string;
  initialSort: Sort;
  searchText?: (row: T) => string;
  onRowClick?: (row: T) => void;
  empty?: ReactNode;
  toolbar?: ReactNode;
}) {
  const [sort, setSort] = useState<Sort>(() => loadSort(storageKey, initialSort));
  const [q, setQ] = useState("");
  const pick = (id: string) => {
    const next = id === sort.id ? { id, desc: !sort.desc } : { id, desc: true };
    setSort(next);
    try {
      localStorage.setItem(storageKey, JSON.stringify(next));
    } catch {
      /* storage full or blocked: sorting still works for this view */
    }
  };
  const view = useMemo(() => {
    let out = [...(rows ?? [])];
    const needle = q.trim().toLowerCase();
    if (needle && searchText) out = out.filter((r) => searchText(r).toLowerCase().includes(needle));
    const col = columns.find((c) => c.id === sort.id);
    if (col?.value) {
      const get = col.value;
      out.sort((a, b) => {
        const va = get(a) ?? -Infinity;
        const vb = get(b) ?? -Infinity;
        const cmp =
          typeof va === "number" && typeof vb === "number"
            ? va - vb
            : String(va).localeCompare(String(vb));
        return sort.desc ? -cmp : cmp;
      });
    }
    return out;
  }, [rows, q, searchText, columns, sort]);

  return (
    <div className="space-y-3">
      {(searchText || toolbar) && (
        <div className="flex flex-wrap items-end gap-3">
          {searchText && (
            <div className="min-w-56 flex-1">
              <Input
                aria-label={`Filter ${caption.toLowerCase()}`}
                type="search"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Filter"
              />
            </div>
          )}
          {toolbar}
        </div>
      )}
      {view.length === 0 ? (
        (empty ?? <EmptyState title="Nothing to show" />)
      ) : (
        <div className="overflow-x-auto rounded-panel border border-hairline">
          <table className="w-full min-w-[40rem] text-sm">
            <caption className="sr-only">{caption}</caption>
            <thead>
              <tr className="sign text-ink-muted">
                {columns.map((c) => {
                  const active = sort.id === c.id;
                  return (
                    <th
                      key={c.id}
                      scope="col"
                      aria-sort={
                        c.value
                          ? active
                            ? sort.desc
                              ? "descending"
                              : "ascending"
                            : "none"
                          : undefined
                      }
                      className={cn(
                        "px-3 py-2.5 font-semibold",
                        c.align === "right" ? "text-right" : "text-left",
                      )}
                    >
                      {c.value ? (
                        <button
                          type="button"
                          onClick={() => pick(c.id)}
                          className="inline-flex items-center gap-1 hover:text-ink"
                        >
                          {c.header}
                          {active &&
                            (sort.desc ? (
                              <ArrowDown className="size-3" aria-hidden />
                            ) : (
                              <ArrowUp className="size-3" aria-hidden />
                            ))}
                        </button>
                      ) : (
                        c.header
                      )}
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {view.map((r) => (
                <tr
                  key={rowKey(r)}
                  onClick={onRowClick ? () => onRowClick(r) : undefined}
                  onKeyDown={
                    onRowClick
                      ? (e) => {
                          if (e.key === "Enter") onRowClick(r);
                        }
                      : undefined
                  }
                  tabIndex={onRowClick ? 0 : undefined}
                  className={cn(
                    "border-t border-hairline [&>td]:px-3 [&>td]:py-2.5",
                    onRowClick && "cursor-pointer hover:bg-inset/60",
                  )}
                >
                  {columns.map((c) => (
                    <td key={c.id} className={c.align === "right" ? "text-right" : "text-left"}>
                      {c.cell(r)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
