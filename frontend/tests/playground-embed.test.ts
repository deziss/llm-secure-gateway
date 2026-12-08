import {
  computeEdges,
  DEFAULT_SETTINGS,
  DEMO_DIMS,
  demoEmbed,
  itemsFromFile,
  parseCsv,
  parseInput,
  parseMathQuery,
} from "@/features/playground/embed/embed-logic";
import {
  computeSim,
  kmeans,
  metricMatrix,
  normalize,
  pca,
} from "@/features/playground/embed/embed-math";

function unitVectors(rows: number[][]) {
  const n = rows.length;
  const d = rows[0]?.length ?? 0;
  const flat = new Float32Array(n * d);
  rows.forEach((r, i) => {
    flat.set(normalize(Float32Array.from(r)), i * d);
  });
  return { n, d, unit: flat };
}

test("parseInput splits lines and reads labels after the last pipe", () => {
  expect(parseInput("cat|animal\ndog|animal", true)).toEqual([
    { text: "cat", label: "animal" },
    { text: "dog", label: "animal" },
  ]);
});

test("parseCsv keeps quoted separators inside a field", () => {
  expect(parseCsv('a,b\n"x,y",z')).toEqual([
    ["a", "b"],
    ["x,y", "z"],
  ]);
});

test("itemsFromFile reads CSV rows as items", () => {
  const items = itemsFromFile("data.csv", "text,label\nhello,greet");
  expect(items.length).toBeGreaterThan(0);
  expect(items[0]?.text).toBeTruthy();
});

test("demo embedding is deterministic, fixed-size and unit length", () => {
  const a = demoEmbed("hello world");
  const b = demoEmbed("hello world");
  expect(a.length).toBe(DEMO_DIMS);
  expect(Array.from(a)).toEqual(Array.from(b));
  const unit = normalize(a);
  const norm = Math.sqrt(Array.from(unit).reduce((s, x) => s + x * x, 0));
  expect(norm).toBeCloseTo(1, 4);
});

test("similarity of a vector with itself is 1 under cosine", () => {
  const { n, d, unit } = unitVectors([
    [1, 0, 0],
    [0, 1, 0],
    [1, 1, 0],
  ]);
  const sim = computeSim(unit, n, d);
  expect(sim[0]).toBeCloseTo(1, 5);
  expect(Array.from(metricMatrix("cosine", sim, unit, n, d))).toEqual(Array.from(sim));
});

test("pca returns n by dims coordinates", () => {
  const { n, d, unit } = unitVectors([
    [1, 0, 0],
    [0, 1, 0],
    [0, 0, 1],
    [1, 1, 0],
  ]);
  const result = pca(computeSim(unit, n, d), n, 2);
  expect(result.coords.length).toBe(n * 2);
});

test("kmeans labels every point with a cluster below k", () => {
  const { n, d, unit } = unitVectors([
    [1, 0, 0],
    [0.9, 0.1, 0],
    [0, 1, 0],
    [0, 0.9, 0.1],
  ]);
  const labels = kmeans(unit, computeSim(unit, n, d), n, d, 2, 7);
  expect(labels.length).toBe(n);
  for (const l of labels) expect(l).toBeGreaterThanOrEqual(0);
  for (const l of labels) expect(l).toBeLessThan(2);
});

test("math query parses signs for analogy terms", () => {
  const terms = parseMathQuery("king - man + woman");
  expect(terms.map((t) => t.text)).toEqual(["king", "man", "woman"]);
  expect(terms.map((t) => t.sign)).toEqual([1, -1, 1]);
});

test("edges are empty when there is no layout", () => {
  expect(computeEdges(null, new Set(), DEFAULT_SETTINGS).edges).toEqual([]);
});
