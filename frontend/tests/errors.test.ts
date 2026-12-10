import { describe, expect, it } from "vitest";
import { formatDetail } from "@/lib/errors";

describe("formatDetail", () => {
  it("reads FastAPI string detail", () => {
    expect(formatDetail({ detail: "nope" }, "fallback")).toBe("nope");
  });
  it("reads OpenAI-style nested error under detail", () => {
    expect(
      formatDetail({ detail: { error: { code: "x", message: "No permission" } } }, "fallback"),
    ).toBe("No permission");
  });
  it("reads top-level OpenAI-style error", () => {
    expect(formatDetail({ error: { message: "Bad key" } }, "fallback")).toBe("Bad key");
  });
  it("falls back for unknown shapes", () => {
    expect(formatDetail({ foo: 1 }, "Request failed (403)")).toBe("Request failed (403)");
    expect(formatDetail("", "Request failed (403)")).toBe("Request failed (403)");
  });
});
