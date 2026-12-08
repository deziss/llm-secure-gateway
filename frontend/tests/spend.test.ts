import {
  fmt4,
  PROVIDERS,
  parseRate,
  per1k,
  sampleCost,
  validatePricing,
} from "@/features/spend/logic";

test("blank rate is not set; text is NaN", () => {
  expect(parseRate("")).toBeNull();
  expect(parseRate(" 2.5 ")).toBe(2.5);
  expect(Number.isNaN(parseRate("abc"))).toBe(true);
});

test("pricing needs input and output, rejects negatives, and needs a model on create", () => {
  const base = { model: "", provider: "*", input: "", output: "", cached: "", description: "" };
  const errs = validatePricing(base, "create");
  expect(errs.model).toBeDefined();
  expect(errs.input).toBeDefined();
  expect(errs.output).toBeDefined();

  const neg = validatePricing({ ...base, model: "m", input: "-1", output: "0" }, "create");
  expect(neg.input).toBe("Enter a number of 0 or more.");
  expect(neg.output).toBeUndefined();
});

test("edit does not need a model name", () => {
  const errs = validatePricing(
    { model: "", provider: "*", input: "1", output: "2", cached: "", description: "" },
    "edit",
  );
  expect(errs).toEqual({});
});

test("per-1K hint and sample estimate", () => {
  expect(per1k(2.5)).toBeCloseTo(0.0025);
  // 100K input at $2/1M = $0.20; 25K output at $8/1M = $0.20
  expect(sampleCost(2, 8)).toBeCloseTo(0.4);
  expect(fmt4(0.4)).toBe("$0.4000");
});

test("provider list starts with the wildcard", () => {
  expect(PROVIDERS[0]).toBe("*");
});
