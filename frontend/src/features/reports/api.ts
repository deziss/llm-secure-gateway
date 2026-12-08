import { queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { reportParams } from "./logic";
import type { PdfResponse, ReportFilters, ReportPayload } from "./types";

export const reportKeys = {
  data: (f: ReportFilters) => ["reports", "data", f.range, f.start ?? null, f.end ?? null] as const,
};

export function reportDataQuery(filters: ReportFilters) {
  return queryOptions({
    queryKey: reportKeys.data(filters),
    queryFn: () => api<ReportPayload>(`/admin/reports/data?${reportParams(filters)}`),
    staleTime: 30_000,
  });
}

/** Renders the PDF server-side and returns the base64 payload for download. */
export async function requestPdf(filters: ReportFilters, generator: string, title: string) {
  const body: Record<string, unknown> = { range: filters.range };
  if (filters.range === "custom") {
    if (filters.start) body.start = filters.start;
    if (filters.end) body.end = filters.end;
  }
  if (generator) {
    const at = generator.indexOf(" / ");
    body.generator = { server: generator.slice(0, at), model: generator.slice(at + 3) };
  }
  if (title.trim()) body.title = title.trim();
  return api<PdfResponse>("/admin/reports/pdf", { method: "POST", body });
}

/** base64 -> Blob -> anchor download, same idiom as the alert-rules export. */
export function downloadPdf(resp: PdfResponse) {
  const bin = atob(resp.bytes);
  const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
  const a = Object.assign(document.createElement("a"), { href: url, download: resp.filename });
  a.click();
  URL.revokeObjectURL(url);
}
