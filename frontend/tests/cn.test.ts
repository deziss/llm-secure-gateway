import { cn } from "@/lib/cn";

test("custom font sizes survive a following text colour", () => {
  expect(cn("text-caption font-medium text-ink-muted")).toBe(
    "text-caption font-medium text-ink-muted",
  );
  expect(cn("text-micro", "text-caption")).toBe("text-caption");
});
