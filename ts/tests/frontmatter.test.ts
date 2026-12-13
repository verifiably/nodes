import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { ValidationError } from "../src/errors.js";
import { nodeFromBytes, nodeFromMarkdown, nodeToMarkdown, splitFrontmatter } from "../src/frontmatter.js";
import { type Node, makeNode } from "../src/node.js";
import { toCanonical } from "../src/projection.js";

const DOC = "---\nid: topic:x\nuid: abc\nkind: topic\ntitle: X\n---\nhello body\n";

describe("frontmatter", () => {
  it("splits the frontmatter block from the body", () => {
    const [fm, body] = splitFrontmatter(DOC);
    expect(fm.id).toBe("topic:x");
    expect(body).toBe("hello body\n");
  });

  it("returns empty frontmatter when no block is present", () => {
    expect(splitFrontmatter("no frontmatter here")).toEqual([{}, "no frontmatter here"]);
  });

  it("throws ValidationError on malformed YAML in the block", () => {
    expect(() => splitFrontmatter("---\nid: : :\n  bad\n---\nb\n")).toThrow(ValidationError);
  });

  it("throws ValidationError when a required field is missing", () => {
    expect(() => nodeFromMarkdown("---\nid: topic:x\nkind: topic\ntitle: X\n---\nb\n")).toThrow(ValidationError);
  });

  it("expands related: sugar and typed relations: in document order", () => {
    const n = nodeFromMarkdown(
      "---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelated:\n- b:2\nrelations:\n- predicate: cites\n  target: c:3\n---\nx\n",
    );
    expect(n.relations.map((r) => [r.predicate, r.target])).toEqual([
      ["relatesTo", "b:2"],
      ["cites", "c:3"],
    ]);
  });

  it("round-trips date metadata semantically", () => {
    const n = makeNode({
      id: "a:1",
      kind: "a",
      title: "A",
      metadata: { created: "2026-06-21", updated: null, version: 3 },
    });
    const back = nodeFromMarkdown(nodeToMarkdown(n));
    expect(back.metadata).toEqual({ created: "2026-06-21", updated: null, version: 3 });
  });

  it("wraps a malformed typed relation as ValidationError (no raw ZodError)", () => {
    // relations: entry missing the required target
    expect(() =>
      nodeFromMarkdown("---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelations:\n- predicate: cites\n---\nx\n"),
    ).toThrow(ValidationError);
  });

  it("wraps a non-string related entry as ValidationError", () => {
    expect(() => nodeFromMarkdown("---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelated:\n- 123\n---\nx\n")).toThrow(
      ValidationError,
    );
  });

  it("rejects a non-list 'related' (scalar or mapping) as ValidationError, never a raw TypeError", () => {
    // scalar
    expect(() => nodeFromMarkdown("---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelated: 123\n---\nx\n")).toThrow(
      ValidationError,
    );
    // mapping
    expect(() => nodeFromMarkdown("---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelated:\n  b: c\n---\nx\n")).toThrow(
      ValidationError,
    );
  });

  it("rejects a non-list 'relations' (scalar or mapping) as ValidationError, never a raw TypeError", () => {
    // scalar
    expect(() => nodeFromMarkdown("---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelations: 7\n---\nx\n")).toThrow(
      ValidationError,
    );
    // a single mapping where a list was expected
    expect(() =>
      nodeFromMarkdown(
        "---\nid: a:1\nuid: u\nkind: a\ntitle: A\nrelations:\n  predicate: cites\n  target: c:3\n---\nx\n",
      ),
    ).toThrow(ValidationError);
  });
});

const malformed = JSON.parse(
  readFileSync(fileURLToPath(new URL("../../fixtures/frontmatter.malformed.json", import.meta.url)), "utf-8"),
) as {
  rejected: string[];
  accepted: string[];
  repeated_key: string[];
  merge_key: string[];
  literal_merge_token: { text: string; f: Record<string, unknown> }[];
};

for (const text of malformed.rejected) {
  it(`rejects ${JSON.stringify(text.slice(0, 48))} with ValidationError`, () => {
    expect(() => nodeFromMarkdown(text)).toThrow(ValidationError);
  });
}
for (const text of malformed.accepted) {
  it(`round-trips ${JSON.stringify(text.slice(0, 48))}`, () => {
    const node = nodeFromMarkdown(text);
    expect(toCanonical(nodeFromMarkdown(nodeToMarkdown(node)))).toEqual(toCanonical(node));
  });
}
// Refused before the later value replaces the earlier one, however the key is spelled.
// `yaml` refuses a repeated scalar key itself; the reader refuses one an alias repeats.
for (const text of malformed.repeated_key) {
  it(`refuses the repeated key in ${JSON.stringify(text.slice(0, 48))}`, () => {
    expect(() => nodeFromMarkdown(text)).toThrow(ValidationError);
    expect(() => nodeFromMarkdown(text)).toThrow(/Map keys must be unique|is repeated/);
  });
}
// PyYAML expands `<<` where `yaml` reads a field: neither reading stands for both.
for (const text of malformed.merge_key) {
  it(`refuses the merge key in ${JSON.stringify(text.slice(0, 48))}`, () => {
    expect(() => nodeFromMarkdown(text)).toThrow(ValidationError);
    expect(() => nodeFromMarkdown(text)).toThrow(/merge/);
  });
}
it("compares an alias key as the scalar its last earlier anchor names, as toJS reads it", () => {
  // Python refuses a redefined anchor outright (§13); TypeScript reads one, so the key an
  // alias stands for is the one at the alias's position, not the anchor's final one.
  const head = "---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n";
  expect(() => nodeFromMarkdown(`${head}  a: {p: &k x, q: &k y}\n  f: {*k : 1, y: 2}\n---\n`)).toThrow(/is repeated/);
  const later = nodeFromMarkdown(`${head}  a: {p: &k x}\n  f: {*k : 1, y: 2}\n  b: {q: &k y}\n---\n`);
  expect(later.facets.f).toEqual({ x: 1, y: 2 });
});
// Under `%YAML 1.1` `yaml` merges an unquoted `<<` key whatever its tag; both readers
// read an explicitly string-tagged one as the field `<<`.
for (const { text, f } of malformed.literal_merge_token) {
  it(`reads the merge token in ${JSON.stringify(text.slice(0, 60))} as the field it names`, () => {
    expect(nodeFromMarkdown(text).facets.f).toEqual(f);
  });
}
it.each(['"<<"', "'<<'", "!!str <<"])("reads %s as an ordinary key and writes it quoted", (key) => {
  const node = nodeFromMarkdown(`---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n    ${key}: "<<"\n---\n`);
  expect(node.facets).toEqual({ f: { "<<": "<<" } });
  const written = nodeToMarkdown(node);
  expect(written).toContain('\n    "<<": "<<"\n');
  expect(nodeFromMarkdown(written).facets).toEqual({ f: { "<<": "<<" } });
});
it("parses unquoted and quoted dates identically", () => {
  const a = nodeFromMarkdown("---\nid: k:a\nuid: u\nkind: k\ntitle: T\ncreated: 2026-01-01\n---\n");
  const b = nodeFromMarkdown('---\nid: k:a\nuid: u\nkind: k\ntitle: T\ncreated: "2026-01-01"\n---\n');
  expect(toCanonical(a)).toEqual(toCanonical(b));
});
it("treats invalid UTF-8 as a ValidationError and preserves a BOM", () => {
  const valid = Buffer.from("---\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n", "utf-8");
  expect(() => nodeFromBytes(Buffer.concat([valid, Buffer.from([0xff])]))).toThrow(ValidationError);
  expect(() => nodeFromBytes(Buffer.from("﻿---\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n", "utf-8"))).toThrow(
    ValidationError,
  );
  expect(nodeFromBytes(valid).id).toBe("k:a");
});
it.each([
  ["title", makeNode({ id: "k:a", kind: "k", title: "x\uD800" })],
  ["facet key", makeNode({ id: "k:a", kind: "k", title: "T", facets: { f: { "\uDC00": 1 } } })],
])("refuses to write a surrogate in the %s", (_, node) => {
  // The reader refuses every surrogate (STANDARD §4.2), so the writer must not emit one.
  expect(() => nodeToMarkdown(node)).toThrow(ValidationError);
});
it.each([
  "\tcol1\tcol2\nrow",
  "a\n\tb",
  "\n\tlead",
  "\t",
  " \t\n",
  // past yaml's 40-character multi-line threshold: a one-space line and an astral run
  "Line one of a note\n \n\tindented code line\n\tmore code",
  `a\n\t${"\u{1F600}".repeat(60)}`,
  `\t${"\u{1F600}".repeat(60)}`,
])("writes %j with no tab in a line's leading whitespace, which libyaml refuses", (value) => {
  const text = nodeToMarkdown(makeNode({ id: "k:a", kind: "k", title: "T", facets: { f: { x: value } } }));
  const frontmatter = text.slice(0, text.indexOf("\n---\n", 4));
  expect(frontmatter.split("\n").filter((line) => /^[ ]*\t/.test(line))).toEqual([]);
  expect(nodeFromMarkdown(text).facets.f.x).toBe(value);
});

const FIXTURES = fileURLToPath(new URL("../../fixtures/", import.meta.url));
const readFixture = (name: string): unknown => JSON.parse(readFileSync(`${FIXTURES}${name}`, "utf-8"));

it("preserves the committed emission of YAML-ambiguous strings and mapping keys", () => {
  const facets = readFixture("frontmatter.ambiguous-scalars.json") as Node["facets"];
  const node = makeNode({ id: "topic:t", uid: "u1", kind: "topic", title: "yes", facets });
  const emitted = nodeToMarkdown(node);
  expect(emitted).toBe(readFileSync(`${FIXTURES}frontmatter.ambiguous-scalars.ts-emit.md`, "utf-8"));
  const parsed = nodeFromMarkdown(emitted);
  expect(parsed.title).toBe("yes");
  expect(parsed.facets).toEqual(facets);
});

const LAST_VALUES = (readFixture("frontmatter.last-value.json") as { values: string[] }).values;
type LastValueEntry = { position: "facet" | "title"; value: string; document: string };

// The facet ends the frontmatter of the first node; the title ends the second's.
const lastValueNodes = (value: string): ["facet" | "title", Node][] => [
  ["facet", makeNode({ id: "k:a", uid: "u", kind: "k", title: "T", facets: { f: { x: value } } })],
  ["title", makeNode({ id: "k:a", uid: "u", kind: "k", title: `T${value}` })],
];
const lastValue = (node: Node, position: "facet" | "title"): unknown =>
  position === "facet" ? node.facets.f.x : node.title;
const emission = (): LastValueEntry[] =>
  LAST_VALUES.flatMap((value) =>
    lastValueNodes(value).map(([position, node]) => ({
      position,
      value: lastValue(node, position) as string,
      document: nodeToMarkdown(node),
    })),
  );

describe("the value ending the frontmatter", () => {
  // LS and PS round-trip within one language only: the two parsers read them differently (§13).
  it.each([...LAST_VALUES, "t ", "t "])("round-trips %j", (value) => {
    for (const [position, node] of lastValueNodes(value)) {
      expect(lastValue(nodeFromMarkdown(nodeToMarkdown(node)), position)).toBe(lastValue(node, position));
    }
  });

  it("the committed ts emission is current (regenerate-and-diff guard)", () => {
    expect(readFixture("frontmatter.last-value.ts-emit.json")).toEqual(emission());
  });

  it("reads the values Python wrote", () => {
    const emitted = readFixture("frontmatter.last-value.py-emit.json") as LastValueEntry[];
    expect(emitted.map((e) => [e.position, e.value])).toEqual(emission().map((e) => [e.position, e.value]));
    for (const entry of emitted) {
      expect(lastValue(nodeFromMarkdown(entry.document), entry.position)).toBe(entry.value);
    }
  });
});
