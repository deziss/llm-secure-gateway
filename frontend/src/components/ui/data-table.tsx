import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight, Search } from "lucide-react";
import { type ReactNode, useMemo, useState } from "react";
import { cn } from "@/lib/cn";
import { Button } from "./button";
import { Input } from "./input";
import { Skeleton } from "./skeleton";

export interface Column<T> {
  id: string;
  header: ReactNode;
  cell: (row: T) => ReactNode;
  /** Present = sortable. Return a number or string. */
  sortValue?: (row: T) => string | number | null | undefined;
  align?: "left" | "right";
  /** Extra classes on th + td (width, hide below a breakpoint: "hidden md:table-cell"). */
  className?: string;
}

export type SortState = { id: string; desc?: boolean } | null;

/** Compare two nullable scalars; null/undefined always sort last regardless of direction. */
export function compareSortValues(
  x: string | number | null | undefined,
  y: string | number | null | undefined,
  desc?: boolean,
): number {
  if (x == null && y == null) return 0;
  if (x == null) return 1;
  if (y == null) return -1;
  const r =
    typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
  return desc ? -r : r;
}

/** Flip ascending/descending for the active column, or activate a new column. */
export function toggleSort(prev: SortState, id: string, defaultDesc = false): SortState {
  if (prev?.id === id) return { id, desc: !prev.desc };
  return defaultDesc ? { id, desc: true } : { id };
}

/** Shared sortable `<th>` for custom tables that cannot use `<DataTable>`. */
export function SortableTh({
  id,
  header,
  sort,
  onSort,
  align,
  className,
}: {
  id: string;
  header: ReactNode;
  sort: SortState;
  onSort: (id: string) => void;
  align?: "left" | "right";
  className?: string;
}) {
  const active = sort?.id === id;
  return (
    <th
      scope="col"
      aria-sort={active ? (sort?.desc ? "descending" : "ascending") : "none"}
      className={cn(
        "sign h-10 px-4 text-left whitespace-nowrap text-ink-muted",
        align === "right" && "text-right",
        className,
      )}
    >
      <button
        type="button"
        className={cn(
          "inline-flex items-center gap-1 uppercase transition-colors hover:text-ink",
          active && "text-ink",
          align === "right" && "ml-auto justify-end",
        )}
        onClick={() => onSort(id)}
      >
        {header}
        {active ? (
          sort?.desc ? (
            <ArrowDown className="size-3 text-accent-fg" aria-hidden />
          ) : (
            <ArrowUp className="size-3 text-accent-fg" aria-hidden />
          )
        ) : (
          <ArrowUpDown className="size-3 opacity-35" aria-hidden />
        )}
      </button>
    </th>
  );
}

/**
 * The one table. Client-side sort, text filter and paging.
 * For server-paged lists (audit) pass all rows of the page and use <Pager> yourself.
 */
export function DataTable<T>({
  rows,
  columns,
  rowKey,
  loading,
  empty,
  searchText,
  searchLabel = "Filter",
  pageSize = 25,
  initialSort,
  toolbar,
  onRowClick,
  caption,
  compact = false,
}: {
  rows: readonly T[] | undefined;
  columns: Column<T>[];
  rowKey: (row: T) => string;
  loading?: boolean;
  empty?: ReactNode;
  /** Present = show a filter box; return the text a row matches on. */
  searchText?: (row: T) => string;
  searchLabel?: string;
  /** Rows per page (default 25; pass 0 for unpaged). */
  pageSize?: number;
  initialSort?: { id: string; desc?: boolean };
  /** Extra controls right of the filter box. */
  toolbar?: ReactNode;
  onRowClick?: (row: T) => void;
  /** Screen-reader table name. */
  caption: string;
  /** Compact cell padding for nested panels and dialogs. */
  compact?: boolean;
}) {
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<SortState>(initialSort ?? null);
  const [page, setPage] = useState(0);

  const view = useMemo(() => {
    let out = [...(rows ?? [])];
    const needle = q.trim().toLowerCase();
    if (needle && searchText) out = out.filter((r) => searchText(r).toLowerCase().includes(needle));
    const col = sort && columns.find((c) => c.id === sort.id);
    if (col?.sortValue) {
      const get = col.sortValue;
      out.sort((a, b) => compareSortValues(get(a), get(b), sort?.desc));
    }
    return out;
  }, [rows, q, sort, columns, searchText]);

  const paged = pageSize > 0;
  const pages = paged ? Math.max(1, Math.ceil(view.length / pageSize)) : 1;
  const current = Math.min(page, pages - 1);
  const slice = paged ? view.slice(current * pageSize, current * pageSize + pageSize) : view;
  const cellPad = compact ? "px-3 py-2" : "px-4 py-2.5";

  return (
    <div className="min-w-0">
      {(searchText || toolbar) && (
        <div
          className={cn(
            "flex flex-wrap items-center gap-2 border-b border-hairline",
            compact ? "px-3 py-2.5" : "px-4 py-3",
          )}
        >
          {searchText && (
            <div className="relative w-full sm:max-w-xs">
              <Search
                aria-hidden
                className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-faint"
              />
              <Input
                type="search"
                aria-label={searchLabel}
                placeholder={searchLabel}
                value={q}
                onChange={(e) => {
                  setQ(e.target.value);
                  setPage(0);
                }}
                className="pl-8"
              />
            </div>
          )}
          {toolbar && <div className="flex flex-wrap items-center gap-2 sm:ml-auto">{toolbar}</div>}
        </div>
      )}
      <div className="relative overflow-x-auto">
        <table className={cn("w-full", compact ? "text-xs sm:text-sm" : "text-sm")}>
          <caption className="sr-only">{caption}</caption>
          <thead>
            <tr className="border-b border-hairline">
              {columns.map((c) =>
                c.sortValue ? (
                  <SortableTh
                    key={c.id}
                    id={c.id}
                    header={c.header}
                    sort={sort}
                    onSort={(id) => setSort((prev) => toggleSort(prev, id))}
                    align={c.align}
                    className={cn(compact && "h-9 px-3", c.className)}
                  />
                ) : (
                  <th
                    key={c.id}
                    scope="col"
                    className={cn(
                      "sign px-4 text-left whitespace-nowrap text-ink-muted",
                      compact ? "h-9 px-3" : "h-10 px-4",
                      c.align === "right" && "text-right",
                      c.className,
                    )}
                  >
                    {c.header}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {loading && !rows
              ? Array.from({ length: 4 }, (_, i) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: static skeleton rows
                  <tr key={i} className="border-b border-hairline last:border-0">
                    <td colSpan={columns.length} className={cellPad}>
                      <Skeleton className="h-5 w-full" />
                    </td>
                  </tr>
                ))
              : slice.map((r) => (
                  <tr
                    key={rowKey(r)}
                    onClick={onRowClick ? () => onRowClick(r) : undefined}
                    className={cn(
                      "border-b border-hairline last:border-0",
                      onRowClick && "cursor-pointer hover:bg-inset",
                    )}
                  >
                    {columns.map((c) => (
                      <td
                        key={c.id}
                        className={cn(
                          cellPad,
                          "align-middle",
                          c.align === "right" && "text-right",
                          c.className,
                        )}
                      >
                        {c.cell(r)}
                      </td>
                    ))}
                  </tr>
                ))}
          </tbody>
        </table>
        {!loading && view.length === 0 && (
          <div className="px-4 py-10 text-center text-sm text-ink-muted">
            {q ? `Nothing matches “${q}”.` : (empty ?? "Nothing here yet.")}
          </div>
        )}
      </div>
      {pages > 1 && <Pager page={current} pages={pages} total={view.length} onPage={setPage} />}
    </div>
  );
}

/** Prev/next footer, for client or server paging. `page` is zero-based. */
export function Pager({
  page,
  pages,
  total,
  onPage,
}: {
  page: number;
  pages: number;
  total?: number;
  onPage: (p: number) => void;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-hairline px-4 py-2 text-caption text-ink-muted">
      <span>
        Page <span className="readout">{page + 1}</span> of <span className="readout">{pages}</span>
        {total !== undefined && (
          <>
            {" "}
            · <span className="readout">{total}</span> rows
          </>
        )}
      </span>
      <div className="flex gap-1">
        <Button size="sm" variant="ghost" disabled={page <= 0} onClick={() => onPage(page - 1)}>
          <ChevronLeft aria-hidden /> Previous
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={page >= pages - 1}
          onClick={() => onPage(page + 1)}
        >
          Next <ChevronRight aria-hidden />
        </Button>
      </div>
    </div>
  );
}
