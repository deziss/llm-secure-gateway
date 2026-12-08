import type { ObsDeployments, ObsLive, ObsModel, ObsServer } from "@/features/dashboard/fleet";
import type {
  GpuHost,
  NodeHost,
  ObsGroup,
  ObsPayload,
  ProcessSnapshot,
  Sink,
} from "@/features/observability/types";

export type LiveTopic =
  | "models"
  | "servers"
  | "groups"
  | "gpus"
  | "nodes"
  | "sinks"
  | "deployments"
  | "process";

export type CollectionTopic = "models" | "servers" | "groups" | "gpus" | "nodes" | "sinks";

export interface TopicCollections {
  models: ObsModel[];
  servers: ObsServer[];
  groups: ObsGroup[];
  gpus: GpuHost[];
  nodes: NodeHost[];
  sinks: Sink[];
}

export interface TopicDelta<T> {
  upsert?: T[];
  remove?: string[];
}

export interface LiveDeploymentsPatch {
  engines?: ObsDeployments["engines"] | TopicDelta<ObsDeployments["engines"][number]>;
  containers?: ObsDeployments["containers"] | TopicDelta<ObsDeployments["containers"][number]>;
  docker_errors?: ObsDeployments["docker_errors"];
  clusters?: ObsDeployments["clusters"] | TopicDelta<ObsDeployments["clusters"][number]>;
}

export interface LivePatch {
  rev?: number;
  revision?: number;
  generated_at?: string;
  instance?: string;
  replicas?: string[];
  scope?: ObsPayload["scope"];
  process?: ProcessSnapshot;
  deployments?: LiveDeploymentsPatch;
  /** LiveHub wire format: `patches[topic] = { upsert, remove } | process | { engines: { upsert, remove }, ... }`. */
  patches?: {
    models?: TopicDelta<ObsModel>;
    servers?: TopicDelta<ObsServer>;
    groups?: TopicDelta<ObsGroup>;
    gpus?: TopicDelta<GpuHost>;
    nodes?: TopicDelta<NodeHost>;
    sinks?: TopicDelta<Sink>;
    deployments?: LiveDeploymentsPatch;
    process?: ProcessSnapshot;
  };
  upsert?: Partial<TopicCollections>;
  upserts?: Partial<TopicCollections>;
  remove?: Partial<Record<CollectionTopic, string[]>>;
  removals?: Partial<Record<CollectionTopic, string[]>>;
  /** Optional single-topic delta format. */
  topic?: CollectionTopic | "deployments" | "process";
  items?: unknown[];
  remove_ids?: string[];
  /** Optional flat collection keys (upsert) + *_remove keys. */
  models?: ObsModel[];
  models_remove?: string[];
  servers?: ObsServer[];
  servers_remove?: string[];
  groups?: ObsGroup[];
  groups_remove?: string[];
  gpus?: GpuHost[];
  gpus_remove?: string[];
  nodes?: NodeHost[];
  nodes_remove?: string[];
  sinks?: Sink[];
  sinks_remove?: string[];
}

const EMPTY_PROCESS: ProcessSnapshot = {};
const EMPTY_DEPLOYMENTS: ObsDeployments = {
  engines: [],
  containers: [],
  docker_errors: [],
  clusters: [],
};

/** Deep equality check for plain JSON structures so unchanged rows preserve object identity. */
export function structuralEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a == null || b == null || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!structuralEqual(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.hasOwn(objB, key) || !structuralEqual(objA[key], objB[key])) return false;
  }
  return true;
}

/**
 * Merges a keyed collection with structural sharing.
 * Unchanged rows retain their exact previous object reference, and the array
 * reference itself is preserved if all rows and their order are unchanged.
 */
export function mergeCollection<T>(
  prev: readonly T[] | undefined,
  incoming: readonly T[],
  keyOf: (item: T) => string,
  options: { replaceAll?: boolean; removeIds?: readonly string[] } = {},
): T[] {
  const prevList = prev ?? [];
  const prevMap = new Map<string, T>();
  for (const item of prevList) prevMap.set(keyOf(item), item);

  let nextList: T[];
  if (options.replaceAll) {
    nextList = incoming.map((item) => {
      const existing = prevMap.get(keyOf(item));
      return existing !== undefined && structuralEqual(existing, item) ? existing : item;
    });
  } else {
    const map = new Map(prevMap);
    for (const id of options.removeIds ?? []) {
      map.delete(id);
      if (id.includes("|")) map.delete(id.replace("|", "/"));
    }
    for (const item of incoming) {
      const id = keyOf(item);
      const existing = map.get(id);
      map.set(id, existing !== undefined && structuralEqual(existing, item) ? existing : item);
    }
    nextList = Array.from(map.values());
  }

  if (
    prev !== undefined &&
    nextList.length === prevList.length &&
    nextList.every((item, i) => item === prevList[i])
  ) {
    return prev as T[];
  }
  return nextList;
}

const modelKey = (m: ObsModel) => `${m.server}/${m.model}`;
const serverKey = (s: ObsServer) => s.name;
const groupKey = (g: ObsGroup) => g.group;
const gpuKey = (h: GpuHost) => h.name;
const nodeKey = (n: NodeHost) => n.name;
const sinkKey = (s: Sink) => s.name;

const containerKey = (c: { host?: string; id?: string; name?: string }) =>
  `${c.host ?? ""}/${c.id || c.name || ""}`;

function mergeDeploymentSlice<T>(
  prev: readonly T[],
  slice: readonly T[] | TopicDelta<T> | undefined,
  keyOf: (item: T) => string,
  replaceAll: boolean,
): T[] {
  if (slice === undefined) return prev as T[];
  if (Array.isArray(slice)) return mergeCollection(prev, slice, keyOf, { replaceAll });
  const delta = slice as TopicDelta<T>;
  return mergeCollection(prev, delta.upsert ?? [], keyOf, {
    replaceAll: false,
    removeIds: delta.remove,
  });
}

function mergeDeployments(
  prev: ObsDeployments | undefined,
  next: Partial<ObsDeployments> | LiveDeploymentsPatch | undefined,
  replaceAll: boolean,
): ObsDeployments | undefined {
  if (next === undefined) return prev;
  const base = prev ?? EMPTY_DEPLOYMENTS;
  const engines = mergeDeploymentSlice(base.engines, next.engines, (e) => e.server, replaceAll);
  const containers = mergeDeploymentSlice(
    base.containers,
    next.containers,
    containerKey,
    replaceAll,
  );
  const docker_errors =
    next.docker_errors !== undefined
      ? mergeCollection(base.docker_errors, next.docker_errors, (d) => d.host, { replaceAll: true })
      : base.docker_errors;
  const clusters = mergeDeploymentSlice(base.clusters, next.clusters, (c) => c.name, replaceAll);

  if (
    prev &&
    engines === prev.engines &&
    containers === prev.containers &&
    docker_errors === prev.docker_errors &&
    clusters === prev.clusters
  ) {
    return prev;
  }
  return { engines, containers, docker_errors, clusters };
}

function shareObject<T>(prev: T | undefined, next: T | undefined): T | undefined {
  if (next === undefined) return prev;
  if (prev !== undefined && structuralEqual(prev, next)) return prev;
  return next;
}

/**
 * Applies a full or topic-filtered snapshot onto the previous payload while
 * preserving object identity for every unchanged row and slice.
 */
export function applySnapshot(
  prev: ObsPayload | undefined,
  incoming: Partial<ObsPayload> & Partial<ObsLive>,
): ObsPayload {
  const models =
    incoming.models !== undefined
      ? mergeCollection(prev?.models, incoming.models, modelKey, { replaceAll: true })
      : (prev?.models ?? []);
  const servers =
    incoming.servers !== undefined
      ? mergeCollection(prev?.servers, incoming.servers, serverKey, { replaceAll: true })
      : (prev?.servers ?? []);
  const groups =
    incoming.groups !== undefined
      ? mergeCollection(prev?.groups, incoming.groups, groupKey, { replaceAll: true })
      : (prev?.groups ?? []);
  const gpus =
    incoming.gpus !== undefined
      ? mergeCollection(prev?.gpus, incoming.gpus, gpuKey, { replaceAll: true })
      : (prev?.gpus ?? []);
  const nodes =
    incoming.nodes !== undefined
      ? mergeCollection(prev?.nodes, incoming.nodes, nodeKey, { replaceAll: true })
      : (prev?.nodes ?? []);
  const sinks =
    incoming.sinks !== undefined
      ? mergeCollection(prev?.sinks, incoming.sinks, sinkKey, { replaceAll: true })
      : (prev?.sinks ?? []);
  const deployments = mergeDeployments(prev?.deployments, incoming.deployments, true);
  const process = shareObject(prev?.process, incoming.process) ?? prev?.process ?? EMPTY_PROCESS;
  const replicas = shareObject(prev?.replicas, incoming.replicas) ?? prev?.replicas ?? [];

  const generated_at = incoming.generated_at ?? prev?.generated_at ?? new Date().toISOString();
  const instance = incoming.instance ?? prev?.instance ?? "";
  const scope = incoming.scope ?? prev?.scope ?? "replica";

  if (
    prev &&
    prev.generated_at === generated_at &&
    prev.instance === instance &&
    prev.scope === scope &&
    prev.replicas === replicas &&
    prev.models === models &&
    prev.servers === servers &&
    prev.groups === groups &&
    prev.gpus === gpus &&
    prev.nodes === nodes &&
    prev.sinks === sinks &&
    prev.deployments === deployments &&
    prev.process === process
  ) {
    return prev;
  }

  return {
    generated_at,
    instance,
    replicas,
    scope,
    models,
    servers,
    groups,
    gpus,
    nodes,
    sinks,
    process,
    ...(deployments !== undefined ? { deployments } : {}),
  };
}

/**
 * Applies an incremental patch (upserts and removals keyed by stable ID) onto
 * the cached payload with structural sharing. Returns `undefined` when no base
 * snapshot exists yet so the caller can trigger a snapshot resync.
 */
export function applyPatch(prev: ObsPayload | undefined, patch: LivePatch): ObsPayload | undefined {
  if (!prev) return undefined;

  const wirePatches = patch.patches;
  const upsertBag = patch.upsert ?? patch.upserts ?? {};
  const removeBag = patch.remove ?? patch.removals ?? {};

  const pickUpsert = <K extends CollectionTopic>(
    topic: K,
    flat: TopicCollections[K] | undefined,
  ): TopicCollections[K] | undefined => {
    const wire = wirePatches?.[topic] as TopicDelta<TopicCollections[K][number]> | undefined;
    if (wire?.upsert !== undefined) return wire.upsert as TopicCollections[K];
    const fromBag = upsertBag[topic];
    if (fromBag !== undefined) return fromBag;
    if (flat !== undefined) return flat;
    if (patch.topic === topic && Array.isArray(patch.items)) {
      return patch.items as TopicCollections[K];
    }
    return undefined;
  };

  const pickRemove = (topic: CollectionTopic, flat: string[] | undefined): string[] | undefined => {
    const wire = wirePatches?.[topic] as TopicDelta<unknown> | undefined;
    if (wire?.remove !== undefined) return wire.remove;
    const fromBag = removeBag[topic];
    if (fromBag !== undefined) return fromBag;
    if (flat !== undefined) return flat;
    if (patch.topic === topic && Array.isArray(patch.remove_ids)) return patch.remove_ids;
    return undefined;
  };

  const applyTopic = <K extends CollectionTopic>(
    topic: K,
    prevList: TopicCollections[K],
    keyOf: (item: TopicCollections[K][number]) => string,
    flatUpsert: TopicCollections[K] | undefined,
    flatRemove: string[] | undefined,
  ): TopicCollections[K] => {
    const up = pickUpsert(topic, flatUpsert);
    const rem = pickRemove(topic, flatRemove);
    if (up === undefined && rem === undefined) return prevList;
    return mergeCollection(prevList, up ?? [], keyOf, {
      replaceAll: false,
      removeIds: rem,
    }) as TopicCollections[K];
  };

  const models = applyTopic("models", prev.models, modelKey, patch.models, patch.models_remove);
  const servers = applyTopic(
    "servers",
    prev.servers,
    serverKey,
    patch.servers,
    patch.servers_remove,
  );
  const groups = applyTopic("groups", prev.groups, groupKey, patch.groups, patch.groups_remove);
  const gpus = applyTopic("gpus", prev.gpus, gpuKey, patch.gpus, patch.gpus_remove);
  const nodes = applyTopic("nodes", prev.nodes, nodeKey, patch.nodes, patch.nodes_remove);
  const sinks = applyTopic("sinks", prev.sinks, sinkKey, patch.sinks, patch.sinks_remove);

  const deployments = mergeDeployments(
    prev.deployments,
    wirePatches?.deployments ?? patch.deployments,
    false,
  );
  const process = shareObject(prev.process, wirePatches?.process ?? patch.process) ?? prev.process;
  const replicas = shareObject(prev.replicas, patch.replicas) ?? prev.replicas;
  const generated_at = patch.generated_at ?? prev.generated_at;
  const instance = patch.instance ?? prev.instance;
  const scope = patch.scope ?? prev.scope;

  if (
    prev.generated_at === generated_at &&
    prev.instance === instance &&
    prev.scope === scope &&
    prev.replicas === replicas &&
    prev.models === models &&
    prev.servers === servers &&
    prev.groups === groups &&
    prev.gpus === gpus &&
    prev.nodes === nodes &&
    prev.sinks === sinks &&
    prev.deployments === deployments &&
    prev.process === process
  ) {
    return prev;
  }

  return {
    generated_at,
    instance,
    replicas,
    scope,
    models,
    servers,
    groups,
    gpus,
    nodes,
    sinks,
    process,
    ...(deployments !== undefined ? { deployments } : {}),
  };
}

/** Parses a numeric SSE event ID or payload revision; returns null when non-numeric. */
export function parseRevision(id: string | number | null | undefined): number | null {
  if (id === null || id === undefined) return null;
  if (typeof id === "number") return Number.isInteger(id) && id >= 0 ? id : null;
  const trimmed = id.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const n = Number(trimmed);
  return Number.isSafeInteger(n) ? n : null;
}

/**
 * Detects missed or out-of-sequence revisions on incremental patches.
 * Returns true if `nextRev` skips ahead (`nextRev > prevRev + 1`) or rewinds
 * (`nextRev < prevRev`, indicating an upstream restart).
 */
export function detectRevisionGap(prevRev: number | null, nextRev: number | null): boolean {
  if (prevRev === null || nextRev === null) return false;
  return nextRev > prevRev + 1 || nextRev < prevRev;
}
