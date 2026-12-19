import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Corpus } from "../src/corpus.js";
import { CollisionError, ValidationError } from "../src/errors.js";
import { nodeToMarkdown } from "../src/frontmatter.js";
import { makeNode } from "../src/node.js";
import { relatesTo } from "../src/relations.js";
import { SNAPSHOT_SCHEMA_VERSION, hashBytes, snapshotPath } from "../src/snapshot.js";

let root: string;
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "nodes-corpus-persist-"));
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

function seed(): Corpus {
  const c = new Corpus(root);
  c.add(
    makeNode({
      id: "topic:a",
      kind: "topic",
      title: "A",
      body: "alpha gamma",
      relations: [relatesTo("topic:a", "topic:b")],
    }),
  );
  c.add(makeNode({ id: "topic:b", kind: "topic", title: "B", body: "beta gamma" }));
  return c;
}

function results(c: Corpus): unknown {
  return {
    searchGamma: c.search("gamma").map((h) => [h.id, h.uid]),
    outboundA: c.outbound("topic:a").map((e) => [e.relation.target, e.targetUid]),
    dangling: c
      .check()
      .filter((f) => f.code === "dangling-ref")
      .map((f) => [f.ref, f.detail]),
  };
}

function freshRebuild(): Corpus {
  rmSync(snapshotPath(root));
  return new Corpus(root);
}

describe("Corpus persistence", () => {
  it("round-trip load matches a fresh rebuild", () => {
    const c = seed();
    c.flushIndex();
    expect(statSync(snapshotPath(root)).isFile()).toBe(true);
    const loaded = new Corpus(root);
    const fresh = freshRebuild();
    expect(results(loaded)).toEqual(results(c));
    expect(results(loaded)).toEqual(results(fresh));
  });

  it("construction never writes the snapshot", () => {
    seed(); // no flush
    expect(existsSync(snapshotPath(root))).toBe(false);
    new Corpus(root); // full rebuild, must not write
    expect(existsSync(snapshotPath(root))).toBe(false);
  });

  it("reconciles a direct on-disk edit (same uid/id, content change)", () => {
    const c = seed();
    c.flushIndex();
    const b = c.store.readFile("topic:b");
    b.body = "beta delta epsilon";
    writeFileSync(c.store.pathFor("topic:b"), nodeToMarkdown(b), "utf-8");
    const reconciled = new Corpus(root);
    expect(reconciled.search("delta").map((h) => [h.id, h.uid])).toEqual([["topic:b", b.uid]]);
  });

  it("reconciles added and deleted files", () => {
    const c = seed();
    c.flushIndex();
    rmSync(c.store.pathFor("topic:a"));
    c.store.writeFile(makeNode({ id: "topic:c", kind: "topic", title: "C", body: "gamma" }));
    const reconciled = new Corpus(root);
    expect(new Set(reconciled.search("gamma").map((h) => h.id))).toEqual(new Set(["topic:b", "topic:c"]));
  });

  it("silently rebuilds from a corrupt snapshot", () => {
    const c = seed();
    c.flushIndex();
    writeFileSync(snapshotPath(root), "{garbage", "utf-8");
    const rebuilt = new Corpus(root); // must not throw
    expect(results(rebuilt)).toEqual(results(c));
  });

  it("propagates a malformed corpus file on construction", () => {
    seed();
    const c2 = new Corpus(root);
    c2.flushIndex();
    writeFileSync(c2.store.pathFor("topic:a"), "---\nnot: valid node\n---\nbody", "utf-8");
    expect(() => new Corpus(root)).toThrow();
  });

  it("raises CollisionError when reconcile introduces a duplicate uid", () => {
    const c = seed();
    c.flushIndex();
    const a = c.store.readFile("topic:a");
    const b = c.store.readFile("topic:b");
    b.uid = a.uid;
    writeFileSync(c.store.pathFor("topic:b"), nodeToMarkdown(b), "utf-8");
    expect(() => new Corpus(root)).toThrow(CollisionError);
  });
});

// The last snapshot schema written by a reader that kept a repeated key's last value.
const LENIENT_SNAPSHOT_VERSION = 2;

/** Seed topic:a and topic:b, then repeat a key in a.md. Given a version, a snapshot of
 * that version already lists those exact bytes, as a reader that admitted them wrote it. */
function repeatAKey(snapshotVersion: number | null): void {
  const c = seed();
  const path = c.store.pathFor("topic:a");
  const repeated = readFileSync(path, "utf-8").replace("title: A\n", "title: A\ntitle: A\n");
  if (snapshotVersion !== null) c.flushIndex();
  writeFileSync(path, repeated, "utf-8");
  if (snapshotVersion === null) return;
  const doc = JSON.parse(readFileSync(snapshotPath(root), "utf-8"));
  doc.version = snapshotVersion;
  const row = doc.manifest.find((r: { path: string }) => r.path === "topic/a.md");
  row.sha256 = hashBytes(readFileSync(path));
  writeFileSync(snapshotPath(root), JSON.stringify(doc), "utf-8");
}

describe.each([
  ["cold", null],
  ["after a lenient snapshot", LENIENT_SNAPSHOT_VERSION],
])("a repeated key, %s", (_, snapshotVersion) => {
  it("refuses strict construction", () => {
    repeatAKey(snapshotVersion);
    expect(() => new Corpus(root)).toThrow(ValidationError);
  });

  it("is excluded by collecting construction beside a healthy neighbour", () => {
    repeatAKey(snapshotVersion);
    const c = new Corpus(root, undefined, undefined, undefined, { mode: "collecting" });
    expect(
      c
        .check()
        .filter((f) => f.code === "parse-error")
        .map((f) => [f.code, f.ref]),
    ).toEqual([["parse-error", "topic/a.md"]]);
    expect(c.all().map((n) => n.id)).toEqual(["topic:b"]);
    expect(c.search("gamma").map((h) => h.id)).toEqual(["topic:b"]);
  });
});

it("trusts unchanged bytes under a current snapshot without decoding them", () => {
  // A warm open skips decoding an unchanged file, so a reader that refuses bytes it used
  // to admit must advance SNAPSHOT_SCHEMA_VERSION for the refusal to reach them.
  repeatAKey(SNAPSHOT_SCHEMA_VERSION);
  expect(
    new Corpus(root)
      .search("gamma")
      .map((h) => h.id)
      .sort(),
  ).toEqual(["topic:a", "topic:b"]);
});

it("discards a v4 snapshot caching a 65-deep document and refuses it", () => {
  const c = seed();
  c.flushIndex();
  const path = c.store.pathFor("topic:a");
  const deep = readFileSync(path, "utf-8").replace(
    "---\n",
    `---\nfacets:\n  f:\n    x: ${"[".repeat(62)}1${"]".repeat(62)}\n`,
  );
  writeFileSync(path, deep, "utf-8");
  const doc = JSON.parse(readFileSync(snapshotPath(root), "utf-8"));
  doc.version = 4;
  const row = doc.manifest.find((r: { path: string }) => r.path === "topic/a.md");
  row.sha256 = hashBytes(readFileSync(path));
  writeFileSync(snapshotPath(root), JSON.stringify(doc), "utf-8");
  expect(() => new Corpus(root)).toThrow(ValidationError);
  expect(() => new Corpus(root)).toThrow(/nested more than 64/);
});
