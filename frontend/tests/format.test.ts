import { formatDetail } from "@/lib/errors";
import { fmtAge, parseUtc } from "@/lib/format";
import { safeNext } from "@/routes/login";

test("naive backend timestamps are read as UTC", () => {
  expect(parseUtc("2026-12-08T10:00:00")?.toISOString()).toBe("2026-12-08T10:00:00.000Z");
  expect(parseUtc("2026-12-08T10:00:00+00:00")?.toISOString()).toBe("2026-12-08T10:00:00.000Z");
  expect(parseUtc("")).toBeNull();
});

test("age readout", () => {
  const now = Date.parse("2026-12-08T10:05:00Z");
  expect(fmtAge("2026-12-08T10:00:00Z", now)).toMatch(/5 min/);
});

test("FastAPI 422 bodies flatten to one line", () => {
  expect(formatDetail({ detail: [{ loc: ["body", "name"], msg: "field required" }] }, "x")).toBe(
    "name: field required",
  );
  expect(formatDetail({ detail: "nope" }, "x")).toBe("nope");
});

test("post-login redirect stays inside the app", () => {
  expect(safeNext("/servers")).toBe("/servers");
  expect(safeNext("//evil.example")).toBe("/");
  expect(safeNext("https://evil.example")).toBe("/");
  expect(safeNext(undefined)).toBe("/");
});
