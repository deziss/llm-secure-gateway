import { useVirtualizer } from "@tanstack/react-virtual";
import { ArrowDown, ArrowUp, ArrowUpDown } from "lucide-react";
import { memo, type ReactNode, useCallback, useMemo, useRef, useState } from "react";
import { compareSortValues, Pager } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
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
  className?: string;
}

type Sort = { id: string; desc: boolean };

const VIRTUALIZE_THRESHOLD = 100;

/** Sort state survives reloads: stored in localStorage under `storageKey`. */
function loadSort(key: string, fallback: Sort): Sort {
  try {
    const v = JSON.parse(localStorage.getItem(key) ?? "null") as Sort | null;
    return v && typeof v.id === "string" && typeof v.desc === "boolean" ? v : fallback;
  } catch {
    return fallback;
  }
}

interface MemoRowProps<T> {
  row: T;
  columns: readonly SortColumn<T>[];
  onRowClick?: (row: T) => void;
}

function RowInner<T>({ row, columns, onRowClick }: MemoRowProps<T>) {
  return (
    <tr
      onClick={onRowClick ? () => onRowClick(row) : undefined}
      onKeyDown={
        onRowClick
          ? (e) => {
              if (e.key === "Enter") onRowClick(row);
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
        <td
          key={c.id}
          className={cn(c.align === "right" ? "text-right" : "text-left", c.className)}
        >
          {c.cell(row)}
        </td>
      ))}
    </tr>
  );
}

const MemoRow = memo(RowInner) as <T>(props: MemoRowProps<T>) => ReactNode;

/**
 * Plain sortable table for the observability tabs that need saved sort order.
 * - Memoized rows keyed by stable `rowKey`
 * - Skips re-sorting when sort key values are unchanged
 * - Virtualizes via `@tanstack/react-virtual` above 100 rows
 */
export function SortTable<T>({
  caption,
  rows,
  columns,
  rowKey,
  storageKey,
  initialSort,
  searchText,
  searchLabel = "Filter",
  onRowClick,
  empty,
  toolbar,
  pageSize: initialPageSize = 15,
  query,
  onQueryChange,
}: {
  caption: string;
  rows: readonly T[] | undefined;
  columns: readonly SortColumn<T>[];
  rowKey: (row: T) => string;
  storageKey: string;
  initialSort: Sort;
  searchText?: (row: T) => string;
  searchLabel?: string;
  onRowClick?: (row: T) => void;
  empty?: ReactNode;
  toolbar?: ReactNode;
  /** Rows per page (default 15; pass 0 for unpaged / virtualized). */
  pageSize?: number;
  /** Controlled text-filter value; when set the parent owns the state. */
  query?: string;
  onQueryChange?: (v: string) => void;
}) {
  const [sort, setSort] = useState<Sort>(() => loadSort(storageKey, initialSort));
  const [qInternal, setQInternal] = useState("");
  const q = query !== undefined ? query : qInternal;
  const setQ = (v: string) => {
    setQInternal(v);
    onQueryChange?.(v);
  };
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(initialPageSize);
  const scrollRef = useRef<HTMLDivElement>(null);

  const pick = useCallback(
    (id: string) => {
      setSort((prev) => {
        const next = id === prev.id ? { id, desc: !prev.desc } : { id, desc: true };
        try {
          localStorage.setItem(storageKey, JSON.stringify(next));
        } catch {
          /* storage full or blocked: sorting still works for this view */
        }
        return next;
      });
    },
    [storageKey],
  );

  const filtered = useMemo(() => {
    const list = rows ?? [];
    const needle = q.trim().toLowerCase();
    if (!needle || !searchText) return list;
    return list.filter((r) => searchText(r).toLowerCase().includes(needle));
  }, [rows, q, searchText]);

  const sortCacheRef = useRef<{
    sortId: string;
    desc: boolean;
    orderKeys: string[];
    sortValuesByKey: Map<string, number | string | null | undefined>;
  } | null>(null);

  const view = useMemo(() => {
    const col = columns.find((c) => c.id === sort.id);
    if (!col?.value) return [...filtered];

    const get = col.value;
    const byKey = new Map<string, T>();
    const nextValues = new Map<string, number | string | null | undefined>();
    for (const r of filtered) {
      const k = rowKey(r);
      byKey.set(k, r);
      nextValues.set(k, get(r));
    }

    const prev = sortCacheRef.current;
    if (
      prev &&
      prev.sortId === sort.id &&
      prev.desc === sort.desc &&
      prev.sortValuesByKey.size === nextValues.size
    ) {
      let unchanged = true;
      for (const [k, val] of nextValues) {
        if (!prev.sortValuesByKey.has(k) || !Object.is(prev.sortValuesByKey.get(k), val)) {
          unchanged = false;
          break;
        }
      }
      if (unchanged) {
        return prev.orderKeys.map((k) => byKey.get(k)).filter((r): r is T => r !== undefined);
      }
    }

    const out = [...filtered].sort((a, b) =>
      compareSortValues(nextValues.get(rowKey(a)), nextValues.get(rowKey(b)), sort.desc),
    );

    sortCacheRef.current = {
      sortId: sort.id,
      desc: sort.desc,
      orderKeys: out.map((r) => rowKey(r)),
      sortValuesByKey: nextValues,
    };
    return out;
  }, [filtered, columns, sort, rowKey]);

  const paged = pageSize > 0;
  const pages = paged ? Math.max(1, Math.ceil(view.length / pageSize)) : 1;
  const current = Math.min(page, pages - 1);
  const displayRows = useMemo(
    () => (paged ? view.slice(current * pageSize, current * pageSize + pageSize) : view),
    [paged, view, current, pageSize],
  );

  const virtualize = !paged && displayRows.length > VIRTUALIZE_THRESHOLD;
  const virtualizer = useVirtualizer({
    count: virtualize ? displayRows.length : 0,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => 48,
    overscan: 12,
    initialRect: { width: 800, height: 600 },
  });

  const virtualItems = virtualize ? virtualizer.getVirtualItems() : [];
  const paddingTop = virtualize && virtualItems.length > 0 ? (virtualItems[0]?.start ?? 0) : 0;
  const paddingBottom =
    virtualize && virtualItems.length > 0
      ? Math.max(0, virtualizer.getTotalSize() - (virtualItems.at(-1)?.end ?? 0))
      : 0;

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
                onChange={(e) => {
                  setQ(e.target.value);
                  setPage(0);
                }}
                placeholder={searchLabel}
              />
            </div>
          )}
          {toolbar}
        </div>
      )}
      {view.length === 0 ? (
        (empty ?? <EmptyState title="Nothing to show" />)
      ) : (
        <div className="rounded-panel border border-hairline bg-raised">
          <div
            ref={scrollRef}
            className={cn(
              "relative overflow-x-auto",
              virtualize && "max-h-[640px] overflow-y-auto",
            )}
          >
            <table className="w-full min-w-[40rem] text-sm">
              <caption className="sr-only">{caption}</caption>
              <thead className={virtualize ? "sticky top-0 z-10 bg-raised" : undefined}>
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
                          "px-3 py-2.5 font-semibold whitespace-nowrap",
                          c.align === "right" ? "text-right" : "text-left",
                          c.className,
                        )}
                      >
                        {c.value ? (
                          <button
                            type="button"
                            onClick={() => pick(c.id)}
                            className={cn(
                              "inline-flex items-center gap-1 transition-colors hover:text-ink",
                              active && "text-ink",
                              c.align === "right" && "ml-auto justify-end",
                            )}
                          >
                            {c.header}
                            {active ? (
                              sort.desc ? (
                                <ArrowDown className="size-3 text-accent-fg" aria-hidden />
                              ) : (
                                <ArrowUp className="size-3 text-accent-fg" aria-hidden />
                              )
                            ) : (
                              <ArrowUpDown className="size-3 opacity-35" aria-hidden />
                            )}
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
                {virtualize ? (
                  <>
                    {paddingTop > 0 && (
                      <tr>
                        <td
                          colSpan={columns.length}
                          style={{ height: `${paddingTop}px`, padding: 0 }}
                        />
                      </tr>
                    )}
                    {virtualItems.map((vi) => {
                      const r = displayRows[vi.index];
                      if (!r) return null;
                      return (
                        <MemoRow
                          key={rowKey(r)}
                          row={r}
                          columns={columns}
                          onRowClick={onRowClick}
                        />
                      );
                    })}
                    {paddingBottom > 0 && (
                      <tr>
                        <td
                          colSpan={columns.length}
                          style={{ height: `${paddingBottom}px`, padding: 0 }}
                        />
                      </tr>
                    )}
                  </>
                ) : (
                  displayRows.map((r) => (
                    <MemoRow key={rowKey(r)} row={r} columns={columns} onRowClick={onRowClick} />
                  ))
                )}
              </tbody>
            </table>
          </div>
          {view.length > 10 && (
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline px-3 py-2 text-caption text-ink-muted">
              <div className="flex items-center gap-2">
                <label htmlFor={`${storageKey}-ps`} className="whitespace-nowrap">
                  Rows per page
                </label>
                <Select
                  id={`${storageKey}-ps`}
                  aria-label="Rows per page"
                  className="h-7 w-20 px-2 py-0 text-xs"
                  value={String(pageSize)}
                  onChange={(e) => {
                    setPageSize(Number(e.target.value));
                    setPage(0);
                  }}
                >
                  <option value="10">10</option>
                  <option value="15">15</option>
                  <option value="25">25</option>
                  <option value="50">50</option>
                  <option value="0">All</option>
                </Select>
              </div>
              {pages > 1 ? (
                <div className="-my-2 -mr-3 ml-auto">
                  <Pager page={current} pages={pages} total={view.length} onPage={setPage} />
                </div>
              ) : (
                <span className="ml-auto">
                  <span className="readout">{view.length}</span> rows
                </span>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
