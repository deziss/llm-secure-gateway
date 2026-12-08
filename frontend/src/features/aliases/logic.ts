import type { ChainTarget } from "./api";

export interface AliasValues {
  alias: string;
  backendName: string;
  modelName: string;
  chainId: string;
}

export interface TargetValues {
  /** Stable React key; never sent to the API. */
  key: string;
  backendName: string;
  model: string;
  translate: boolean;
}

export interface ChainValues {
  name: string;
  targets: TargetValues[];
}

export type FormErrors = Record<string, string>;

export function validateAlias(v: AliasValues): FormErrors {
  const e: FormErrors = {};
  if (!v.alias.trim()) e.alias = "Enter the virtual model name clients will send.";
  if (!v.backendName) e.backendName = "Choose the server this alias routes to.";
  if (!v.modelName.trim()) e.modelName = "Enter the real model name on that server.";
  return e;
}

/** Errors keyed "name" and "target:<index>:<field>". */
export function validateChain(v: ChainValues): FormErrors {
  const e: FormErrors = {};
  if (!v.name.trim()) e.name = "Name the chain so aliases can refer to it.";
  if (v.targets.length === 0) e.targets = "Add at least one target.";
  v.targets.forEach((t, i) => {
    if (!t.backendName) e[`target:${i}:backendName`] = "Choose a server.";
    if (!t.model.trim()) e[`target:${i}:model`] = "Enter a model, or * for any model.";
  });
  return e;
}

export function toAliasPayload(v: AliasValues) {
  return {
    alias: v.alias.trim(),
    backend_name: v.backendName,
    model_name: v.modelName.trim(),
    fallback_chain_id: v.chainId ? Number(v.chainId) : null,
  };
}

export function toChainPayload(v: ChainValues): { name: string; targets: ChainTarget[] } {
  return {
    name: v.name.trim(),
    targets: v.targets.map((t) => ({
      backend_name: t.backendName,
      model: t.model.trim(),
      translate: t.translate,
    })),
  };
}

let targetSeq = 0;

/** A blank priority row with a key that survives reordering and removal. */
export const newTarget = (): TargetValues => ({
  key: `t${++targetSeq}`,
  backendName: "",
  model: "",
  translate: false,
});
