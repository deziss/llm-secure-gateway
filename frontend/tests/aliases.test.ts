import {
  newTarget,
  toAliasPayload,
  toChainPayload,
  validateAlias,
  validateChain,
} from "@/features/aliases/logic";

test("alias needs a name, a server and a real model", () => {
  expect(validateAlias({ alias: "", backendName: "", modelName: "", chainId: "" })).toEqual({
    alias: "Enter the virtual model name clients will send.",
    backendName: "Choose the server this alias routes to.",
    modelName: "Enter the real model name on that server.",
  });
});

test("alias payload turns a chosen chain into its id and none into null", () => {
  const base = { alias: " smart ", backendName: "gpu-a", modelName: "llama3", chainId: "" };
  expect(toAliasPayload(base)).toEqual({
    alias: "smart",
    backend_name: "gpu-a",
    model_name: "llama3",
    fallback_chain_id: null,
  });
  expect(toAliasPayload({ ...base, chainId: "7" }).fallback_chain_id).toBe(7);
});

test("chain needs a name and at least one target with server and model", () => {
  const empty = validateChain({ name: "", targets: [] });
  expect(empty.name).toBeDefined();
  expect(empty.targets).toBeDefined();

  const partial = validateChain({
    name: "prod",
    targets: [{ ...newTarget(), backendName: "", model: "" }],
  });
  expect(partial["target:0:backendName"]).toBeDefined();
  expect(partial["target:0:model"]).toBeDefined();
});

test("chain payload drops the UI key and trims the model", () => {
  const t = newTarget();
  const body = toChainPayload({
    name: " prod ",
    targets: [{ key: t.key, backendName: "gpu-a", model: " * ", translate: true }],
  });
  expect(body).toEqual({
    name: "prod",
    targets: [{ backend_name: "gpu-a", model: "*", translate: true }],
  });
});

test("new targets get distinct keys", () => {
  expect(newTarget().key).not.toBe(newTarget().key);
});
