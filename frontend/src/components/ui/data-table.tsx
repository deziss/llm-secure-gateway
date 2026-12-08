import { ArrowDown, ArrowUp, ChevronLeft, ChevronRight, Search } from "lucide-react";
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
}: {
  rows: readonly T[] | undefined;
  columns: Column<T>[];
  rowKey: (row: T) => string;
  loading?: boolean;
  empty?: ReactNode;
  /** Present = show a filter box; return the text a row matches on. */
  searchText?: (row: T) => string;
  searchLabel?: string;
  pageSize?: number;
  initialSort?: { id: string; desc?: boolean };
  /** Extra controls right of the filter box. */
  toolbar?: ReactNode;
  onRowClick?: (row: T) => void;
  /** Screen-reader table name. */
  caption: string;
}) {
  const [q, setQ] = useState("");
  const [sort, setSort] = useState(initialSort ?? null);
  const [page, setPage] = useState(0);

  const view = useMemo(() => {
    let out = [...(rows ?? [])];
    const needle = q.trim().toLowerCase();
    if (needle && searchText) out = out.filter((r) => searchText(r).toLowerCase().includes(needle));
    const col = sort && columns.find((c) => c.id === sort.id);
    if (col?.sortValue) {
      const get = col.sortValue;
      out.sort((a, b) => {
        const x = get(a);
        const y = get(b);
        if (x == null && y == null) return 0;
        if (x == null) return 1;
        if (y == null) return -1;
        const r =
          typeof x === "number" && typeof y === "number"
            ? x - y
            : String(x).localeCompare(String(y));
        return sort?.desc ? -r : r;
      });
    }
    return out;
  }, [rows, q, sort, columns, searchText]);

  const pages = Math.max(1, Math.ceil(view.length / pageSize));
  const current = Math.min(page, pages - 1);
  const slice = view.slice(current * pageSize, current * pageSize + pageSize);

  return (
    <div className="min-w-0">
      {(searchText || toolbar) && (
        <div className="flex flex-wrap items-center gap-2 border-b border-hairline px-4 py-3">
          {searchText && (
            <div className="relative w-full max-w-xs">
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
          {toolbar && <div className="ml-auto flex flex-wrap items-center gap-2">{toolbar}</div>}
        </div>
      )}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <caption className="sr-only">{caption}</caption>
          <thead>
            <tr className="border-b border-hairline">
              {columns.map((c) => {
                const active = sort?.id === c.id;
                return (
                  <th
                    key={c.id}
                    scope="col"
                    aria-sort={active ? (sort?.desc ? "descending" : "ascending") : undefined}
                    className={cn(
                      "sign h-10 px-4 text-left whitespace-nowrap text-ink-muted",
                      c.align === "right" && "text-right",
                      c.className,
                    )}
                  >
                    {c.sortValue ? (
                      <button
                        type="button"
                        className="inline-flex items-center gap-1 uppercase hover:text-ink"
                        onClick={() =>
                          setSort(active && !sort?.desc ? { id: c.id, desc: true } : { id: c.id })
                        }
                      >
                        {c.header}
                        {active &&
                          (sort?.desc ? (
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
            {loading && !rows
              ? Array.from({ length: 4 }, (_, i) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: static skeleton rows
                  <tr key={i} className="border-b border-hairline last:border-0">
                    <td colSpan={columns.length} className="px-4 py-3">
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
                          "px-4 py-2.5 align-middle",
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
    <div className="flex items-center justify-between gap-2 border-t border-hairline px-4 py-2 text-caption text-ink-muted">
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
