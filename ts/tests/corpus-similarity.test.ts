import { existsSync, mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Corpus } from "../src/corpus.js";
import { EmbedderRequiredError } from "../src/errors.js";
import { makeNode } from "../src/node.js";
import { relatesTo } from "../src/relations.js";
import { type Embedder, type Vector, embedText, textHash } from "../src/similarity.js";
import { RecordingExecutor } from "./_executors.js";

function listAllFiles(dir: string, base = dir): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...listAllFiles(full, base));
    } else if (entry.isFile()) {
      out.push(relative(base, full).replaceAll("\\", "/"));
    }
  }
  return out.sort();
}

let root: string;
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "nodes-corpus-sim-"));
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

class TableEmbedder implements Embedder {
  readonly cacheNamespace = "test-v1";
  private table: Map<string, Vector>;
  constructor(table: Map<string, Vector>) {
    this.table = table;
  }
  embed(texts: string[]): Vector[] {
    return texts.map((t) => {
      const v = this.table.get(t);
      if (v === undefined) throw new Error(`no vector for ${JSON.stringify(t)}`);
      return v;
    });
  }
}

const TABLE = new Map<string, Vector>([
  ["cat\n\n", [1, 0.1, 0, 0]],
  ["dog\n\n", [0.9, 0.2, 0, 0]],
  ["car\n\n", [0, 0, 1, 0.1]],
  ["kitten\n\n", [1, 0.1, 0, 0]], // same vector as cat (content-addressed cache shares it)
]);

describe("Corpus similarity (opt-in)", () => {
  it("raises EmbedderRequiredError when no embedder was supplied (before ref resolution)", () => {
    const c = new Corpus(root);
    expect(() => c.similar("topic:anything")).toThrow(EmbedderRequiredError);
    expect(() => c.queryVector([1, 0, 0, 0])).toThrow(EmbedderRequiredError);
    expect(() => c.similarText("cat")).toThrow(EmbedderRequiredError);
  });

  it("similar over an embedder-backed corpus ranks by cosine and excludes self", () => {
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    c.add(makeNode({ id: "topic:dog", kind: "topic", title: "dog" }));
    c.add(makeNode({ id: "topic:car", kind: "topic", title: "car" }));
    expect(c.similar("topic:cat").map((h) => h.id)).toEqual(["topic:dog", "topic:car"]);
    expect(c.queryVector([0.95, 0.15, 0, 0]).map((h) => h.id)).toEqual(["topic:cat", "topic:dog", "topic:car"]);
    expect(c.similarText("cat\n\n").map((h) => h.id)).toEqual(["topic:cat", "topic:dog", "topic:car"]);
  });

  it("delete removes a node from the vector index", () => {
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    c.add(makeNode({ id: "topic:dog", kind: "topic", title: "dog" }));
    c.delete("topic:dog");
    expect(c.similar("topic:cat")).toEqual([]); // dog was the only other vector
  });

  it("a failing embed leaves the corpus completely unmutated (fail before disk write)", () => {
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE));
    // "ghost\n\n" is absent from the table -> embed throws inside add's prepare, before writeFile
    expect(() => c.add(makeNode({ id: "topic:ghost", kind: "topic", title: "ghost" }))).toThrow();
    expect(existsSync(join(root, "topic", "ghost.md"))).toBe(false);
    expect(readdirSync(root)).toEqual([]);
    expect(c.all()).toEqual([]); // no file written
    expect(() => c.get("topic:ghost")).toThrow(); // not in the structural index either
  });

  it("failing add on dim mismatch writes neither node file nor vector cache entry", () => {
    const table = new Map<string, Vector>([
      ["cat\n\n", [1, 0]],
      ["bad dim\n\nfresh", [1, 0, 0]],
    ]);
    const c = new Corpus(root, undefined, new TableEmbedder(table));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    const filesBefore = listAllFiles(root);

    const bad = makeNode({ id: "topic:bad-dim", kind: "topic", title: "bad dim", body: "fresh" });
    const cacheFile = join(root, ".nodes-index", "vectors", "test-v1", `${textHash(embedText(bad))}.json`);

    expect(() => c.add(bad)).toThrow(RangeError);
    expect(existsSync(join(root, "topic", "bad-dim.md"))).toBe(false);
    expect(existsSync(cacheFile)).toBe(false);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.search("bad")).toEqual([]);
    expect(c.all().map((n) => n.id)).toEqual(["topic:cat"]);
    expect(() => c.get("topic:bad-dim")).toThrow();

    // Retrying after repairing the embedder succeeds (no poisoned cache file persisted).
    table.set(embedText(bad), [0, 1]);
    c.add(bad);
    expect(existsSync(join(root, "topic", "bad-dim.md"))).toBe(true);
    expect(existsSync(cacheFile)).toBe(true);
  });

  it("failing add on zero-norm vector writes neither node file nor vector cache entry", () => {
    const table = new Map<string, Vector>([
      ["cat\n\n", [1, 0]],
      ["zero vec\n\nfresh", [0, 0]],
    ]);
    const c = new Corpus(root, undefined, new TableEmbedder(table));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    const filesBefore = listAllFiles(root);

    const bad = makeNode({ id: "topic:zero", kind: "topic", title: "zero vec", body: "fresh" });
    const cacheFile = join(root, ".nodes-index", "vectors", "test-v1", `${textHash(embedText(bad))}.json`);

    expect(() => c.add(bad)).toThrow(RangeError);
    expect(existsSync(join(root, "topic", "zero.md"))).toBe(false);
    expect(existsSync(cacheFile)).toBe(false);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.search("zero")).toEqual([]);
    expect(c.all().map((n) => n.id)).toEqual(["topic:cat"]);
    expect(() => c.get("topic:zero")).toThrow();

    // Retrying after repairing the embedder succeeds (no poisoned cache file persisted).
    table.set(embedText(bad), [0, 1]);
    c.add(bad);
    expect(existsSync(join(root, "topic", "zero.md"))).toBe(true);
    expect(existsSync(cacheFile)).toBe(true);
  });

  it("failing add on non-finite vector writes neither node file nor vector cache entry", () => {
    const table = new Map<string, Vector>([
      ["cat\n\n", [1, 0]],
      ["nan vec\n\nfresh", [Number.NaN, 1]],
    ]);
    const c = new Corpus(root, undefined, new TableEmbedder(table));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    const filesBefore = listAllFiles(root);

    const bad = makeNode({ id: "topic:nan", kind: "topic", title: "nan vec", body: "fresh" });
    const cacheFile = join(root, ".nodes-index", "vectors", "test-v1", `${textHash(embedText(bad))}.json`);

    expect(() => c.add(bad)).toThrow(TypeError);
    expect(existsSync(join(root, "topic", "nan.md"))).toBe(false);
    expect(existsSync(cacheFile)).toBe(false);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.search("nan")).toEqual([]);
    expect(c.all().map((n) => n.id)).toEqual(["topic:cat"]);
  });

  it("failing add on zero-norm vector on empty corpus writes no files or directories", () => {
    const bad = makeNode({ id: "topic:zero", kind: "topic", title: "zero empty", body: "fresh" });
    const c = new Corpus(root, undefined, new TableEmbedder(new Map([[embedText(bad), [0, 0]]])));
    expect(() => c.add(bad)).toThrow(RangeError);
    expect(readdirSync(root)).toEqual([]);
  });

  it("rename carries the new id into the vector index (no re-embed; same content)", () => {
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    c.add(makeNode({ id: "topic:dog", kind: "topic", title: "dog" }));
    c.rename("topic:cat", "topic:feline");
    // dog's nearest neighbor (cat) is now reported under the new id, and the old id is gone
    const hits = c.similar("topic:dog");
    expect(hits[0].id).toBe("topic:feline");
    expect(hits.map((h) => h.id)).toContain("topic:feline");
    expect(hits.map((h) => h.id)).not.toContain("topic:cat");
  });

  it("add rejects missing prepared vector before executor.execute", () => {
    const executors: RecordingExecutor[] = [];
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE), (r) => {
      const ex = new RecordingExecutor(r);
      executors.push(ex);
      return ex;
    });
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    const plansBefore = executors[0].plans.length;
    const filesBefore = listAllFiles(root);

    if (c.vectorIndex === undefined) throw new Error("test requires vectorIndex");
    vi.spyOn(c.vectorIndex, "prepare").mockImplementation(() => undefined as never);

    expect(() => c.add(makeNode({ id: "topic:dog", kind: "topic", title: "dog" }))).toThrow(
      /vector preparation returned invalid payload/,
    );
    expect(executors[0].plans.length).toBe(plansBefore);
    expect(existsSync(join(root, "topic", "dog.md"))).toBe(false);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.index.resolveUid("topic:dog")).toBeNull();
    expect(c.search("dog")).toEqual([]);
    expect(c.all().map((n) => n.id)).toEqual(["topic:cat"]);
  });

  it("rename rejects missing prepared vector for node or referrer before executor.execute", () => {
    const executors: RecordingExecutor[] = [];
    const c = new Corpus(root, undefined, new TableEmbedder(TABLE), (r) => {
      const ex = new RecordingExecutor(r);
      executors.push(ex);
      return ex;
    });
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    c.add(
      makeNode({
        id: "topic:dog",
        kind: "topic",
        title: "dog",
        relations: [relatesTo("topic:dog", "topic:cat")],
      }),
    );
    if (c.vectorIndex === undefined) throw new Error("test requires vectorIndex");
    const realPrepare = c.vectorIndex.prepare.bind(c.vectorIndex);
    const plansBefore = executors[0].plans.length;
    const filesBefore = listAllFiles(root);

    // Missing prepared vector for renamed node itself.
    const spy = vi.spyOn(c.vectorIndex, "prepare").mockImplementation(() => undefined as never);
    expect(() => c.rename("topic:cat", "topic:feline")).toThrow(/vector preparation returned invalid payload/);
    expect(executors[0].plans.length).toBe(plansBefore);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.index.resolveUid("topic:cat")).not.toBeNull();
    expect(c.index.resolveUid("topic:feline")).toBeNull();

    // Missing prepared vector for a referrer (renamed node succeeds).
    spy.mockImplementation((node, embedder, cache) => {
      if (node.id === "topic:dog") return undefined as never;
      return realPrepare(node, embedder, cache);
    });
    expect(() => c.rename("topic:cat", "topic:feline")).toThrow(/vector preparation returned invalid payload/);
    expect(executors[0].plans.length).toBe(plansBefore);
    expect(listAllFiles(root)).toEqual(filesBefore);
    expect(c.index.resolveUid("topic:cat")).not.toBeNull();
    expect(c.index.resolveUid("topic:feline")).toBeNull();
    expect(c.get("topic:dog").relations[0].target).toBe("topic:cat");
  });

  it("rename with a referrer preserves id-only vector refresh without re-embedding", () => {
    const calls: string[][] = [];
    class CountingEmbedder extends TableEmbedder {
      override embed(texts: string[]): Vector[] {
        calls.push([...texts]);
        return super.embed(texts);
      }
    }
    const c = new Corpus(root, undefined, new CountingEmbedder(TABLE));
    c.add(makeNode({ id: "topic:cat", kind: "topic", title: "cat" }));
    c.add(
      makeNode({
        id: "topic:dog",
        kind: "topic",
        title: "dog",
        relations: [relatesTo("topic:dog", "topic:cat")],
      }),
    );
    const callsBefore = calls.length;

    c.rename("topic:cat", "topic:feline");

    expect(calls.length).toBe(callsBefore);
    expect(c.similar("topic:dog").map((h) => h.id)).toEqual(["topic:feline"]);
    expect(c.queryVector([1, 0.1, 0, 0], 1).map((h) => h.id)).toEqual(["topic:feline"]);
    expect(c.get("topic:dog").relations[0].target).toBe("topic:feline");
  });
});
