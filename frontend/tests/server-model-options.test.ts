import {
  EMPTY_FORM,
  formModelOptions,
  modelOptionsError,
  toCreatePayload,
  toModelOptionsPayload,
  toUpdatePayload,
  validateServerForm,
} from "@/features/servers/logic";

test("empty and default model options are not sent", () => {
  expect(
    toModelOptionsPayload({
      a: { textOnly: false, maxContext: "", contextFallback: "  " },
      b: { textOnly: true, maxContext: " 8192 ", contextFallback: " big " },
    }),
  ).toEqual({ b: { text_only: true, max_context: 8192, context_fallback: "big" } });
});

test("stored options load into form state and round-trip", () => {
  const stored = { q: { text_only: true, max_context: 262144, context_fallback: "big-context" } };
  const form = formModelOptions(stored);
  expect(form.q).toEqual({ textOnly: true, maxContext: "262144", contextFallback: "big-context" });
  expect(toModelOptionsPayload(form)).toEqual(stored);
  expect(formModelOptions(null)).toEqual({});
});

test("update payload always carries model_options so removals clear them", () => {
  const body = toUpdatePayload({ ...EMPTY_FORM, baseUrl: "x:1", modelOptions: {} });
  expect(body.model_options).toEqual({});
});

test("create payload only carries model_options when some are set", () => {
  expect(toCreatePayload({ ...EMPTY_FORM, name: "a", baseUrl: "h:1" })).not.toHaveProperty(
    "model_options",
  );
  const body = toCreatePayload({
    ...EMPTY_FORM,
    name: "a",
    baseUrl: "h:1",
    modelOptions: { q: { textOnly: true, maxContext: "", contextFallback: "" } },
  });
  expect(body.model_options).toEqual({ q: { text_only: true } });
});

test("max context must be a whole number in the gateway range", () => {
  const msg = (maxContext: string) =>
    modelOptionsError({ q: { textOnly: false, maxContext, contextFallback: "" } });
  expect(msg("")).toBeNull();
  expect(msg("256")).toBeNull();
  expect(msg("10000000")).toBeNull();
  expect(msg("255")).toMatch(/whole number from 256/);
  expect(msg("10000001")).toMatch(/whole number from 256/);
  expect(msg("8192.5")).toMatch(/whole number/);
  expect(msg("abc")).toMatch(/whole number/);
});

test("a model cannot fall back to itself", () => {
  expect(modelOptionsError({ q: { textOnly: false, maxContext: "", contextFallback: "q" } })).toBe(
    "q cannot fall back to itself.",
  );
  expect(
    modelOptionsError({ q: { textOnly: false, maxContext: "", contextFallback: "other" } }),
  ).toBeNull();
});

test("form validation surfaces model option errors", () => {
  const errors = validateServerForm(
    {
      ...EMPTY_FORM,
      name: "a",
      baseUrl: "h:1",
      modelOptions: { q: { textOnly: false, maxContext: "100", contextFallback: "" } },
    },
    "create",
  );
  expect(errors.modelOptions).toMatch(/Max context for q/);
});
