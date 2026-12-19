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
  refused_by_rule: Record<string, string[]>;
  values: { text: string; f: Record<string, unknown> }[];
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
for (const [reason, texts] of Object.entries(malformed.refused_by_rule)) {
  it.each(texts)(`refuses %j as a ${reason}`, (text) => {
    expect(() => nodeFromMarkdown(text)).toThrow(ValidationError);
    expect(() => nodeFromMarkdown(text)).toThrow(reason);
  });
}
// `yaml` closes a quoted scalar at an escaped quote when the next line is not indented, and
// reads the rest as a comment; Python reads the whole scalar (§13).
it.each([
  ["single", "x: '''\n# b'"],
  ["double", 'x: "\\"\n# b"'],
])("refuses a %s-quoted scalar yaml closes at an escaped quote", (_, scalar) => {
  const text = `---\n${scalar}\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n`;
  expect(() => nodeFromMarkdown(text)).toThrow(/closing quote/);
});
it.each(malformed.values)("reads the pinned value of $text", ({ text, f }) => {
  const node = nodeFromMarkdown(text);
  expect(node.facets.f).toEqual(f);
  expect(nodeFromMarkdown(nodeToMarkdown(node)).facets).toEqual(node.facets);
});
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
it.each([new Date(0), 1n, new Map(), new Uint8Array(1)])("refuses to write %o, which no reader reads back", (value) => {
  const node = makeNode({ id: "k:a", kind: "k", title: "T", facets: { f: { x: [value] } } });
  expect(() => nodeToMarkdown(node)).toThrow(/cannot be written/);
});

function nestedLists(levels: number): unknown {
  let value: unknown = 1;
  for (let i = 0; i < levels; i++) value = [value];
  return value;
}

function nestedMaps(levels: number): Record<string, unknown> {
  let value: unknown = 1;
  for (let i = 0; i < levels; i++) value = { a: value };
  return value as Record<string, unknown>;
}

it.each([
  ["closed-flow-seq-30k", `x: ${"[".repeat(30_000)}1${"]".repeat(30_000)}`],
  ["tagged-and-flow-seq-30k", `y: !!str a\n    x: ${"[".repeat(30_000)}1${"]".repeat(30_000)}`],
  ["unclosed-flow-seq-30k", `x: ${"[".repeat(30_000)}`],
  ["flow-pair-15k", `x: ${"[a: ".repeat(15_000)}1${"]".repeat(15_000)}`],
  ["block-seq-5k", `x:\n    ${"- ".repeat(5_000)}1`],
  ["block-seq-3k-before-dedent", `x:\n    ${"- ".repeat(3_000)}1\ntitle2: T2`],
  ["explicit-key-5k-before-dedent", `x:\n    ${"? ".repeat(5_000)}1\ntitle2: T2`],
  [
    "block-map-3k-before-dedent",
    `${Array.from({ length: 3_000 }, (_, i) => `${i === 0 ? "" : "  ".repeat(i + 2)}m:`).join("\n")} 1\ntitle2: T2`,
  ],
])("refuses %s before composing", (_, payload) => {
  const doc = `---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n    ${payload}\n---\n`;
  expect(() => nodeFromMarkdown(doc)).toThrow(ValidationError);
  expect(() => nodeFromMarkdown(doc)).toThrow(/nested more than 64/);
});

it("accepts writing 64 nested collections and refuses 65", () => {
  const ok = makeNode({
    id: "k:a",
    uid: "u",
    kind: "k",
    title: "T",
    facets: { f: { x: nestedLists(61) } },
    relations: [{ source: "k:a", predicate: "p", target: "k:b", directed: true, weight: null, attrs: nestedMaps(61) }],
  });
  const reparsed = nodeFromMarkdown(nodeToMarkdown(ok));
  expect(reparsed.facets).toEqual(ok.facets);
  expect(reparsed.relations).toEqual(ok.relations);

  const deepFacet = makeNode({ id: "k:a", uid: "u", kind: "k", title: "T", facets: { f: { x: nestedLists(62) } } });
  expect(() => nodeToMarkdown(deepFacet)).toThrow(ValidationError);
  expect(() => nodeToMarkdown(deepFacet)).toThrow(/cannot be written.*nested more than 64/);

  const deepAttr = makeNode({
    id: "k:a",
    uid: "u",
    kind: "k",
    title: "T",
    relations: [{ source: "k:a", predicate: "p", target: "k:b", directed: true, weight: null, attrs: nestedMaps(62) }],
  });
  expect(() => nodeToMarkdown(deepAttr)).toThrow(ValidationError);
  expect(() => nodeToMarkdown(deepAttr)).toThrow(/cannot be written.*nested more than 64/);
});

it("reads and writes shared-reference chains and diamond aliases within the 64-level limit", () => {
  let shared: unknown = [1];
  const facet: Record<string, unknown> = { a0: shared };
  for (let i = 1; i < 8; i++) {
    shared = [shared];
    facet[`a${i}`] = shared;
  }
  const node = makeNode({ id: "k:a", uid: "u", kind: "k", title: "T", facets: { f: facet } });
  expect(nodeFromMarkdown(nodeToMarkdown(node)).facets).toEqual(node.facets);

  const diamondLines = [
    "    a0: &a0 [1, 1]",
    ...Array.from({ length: 21 }, (_, i) => `    a${i + 1}: &a${i + 1} [*a${i}, *a${i}]`),
  ];
  const diamondOk = `---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n${diamondLines.join("\n")}\n---\n`;
  const start = performance.now();
  const parsed = nodeFromMarkdown(diamondOk);
  expect(performance.now() - start).toBeLessThan(200);
  expect((parsed.facets.f.a21 as unknown[]).length).toBe(2);

  const diamond65 = `---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n${diamondLines.join("\n")}\n    deep: ${"[".repeat(40)}*a21${"]".repeat(40)}\n---\n`;
  expect(() => nodeFromMarkdown(diamond65)).toThrow(ValidationError);
  expect(() => nodeFromMarkdown(diamond65)).toThrow(/nested more than 64/);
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
  const fromPython = nodeFromMarkdown(readFileSync(`${FIXTURES}frontmatter.ambiguous-scalars.py-emit.md`, "utf-8"));
  expect(fromPython.title).toBe("yes");
  expect(fromPython.facets).toEqual(facets);
});

it.each([
  ["exact-1024-implicit", `${"a".repeat(1016)}\u2028`, false],
  ["exact-1025-explicit", `${"a".repeat(1017)}\u2028`, true],
  ["180-del", "\x7f".repeat(180), true],
  ["1010a-ls-8b", `${"a".repeat(1010)}\u2028${"b".repeat(8)}`, true],
  ["1000a-5nel", `${"a".repeat(1000)}\u0085\u0085\u0085\u0085\u0085`, true],
  ["1017a-ps", `${"a".repeat(1017)}\u2029`, true],
  ["1017a-fffe", `${"a".repeat(1017)}\ufffe`, true],
  ["1017a-ffff", `${"a".repeat(1017)}\uffff`, true],
  ["1017a-nul", `${"a".repeat(1017)}\x00`, true],
  ["512-both-quotes", `'${'"'.repeat(512)}`, true],
  ["1020a-ls-nl", `${"a".repeat(1015)}\u2028\n`, true],
])("writes and reads back long escaped mapping key %s across every key position", (_, key, explicit) => {
  const node = makeNode({
    id: "k:a",
    uid: "u\x7f1",
    kind: "k",
    title: "T\u20281",
    relations: [
      { source: "k:a", predicate: "p", target: "k:b", directed: true, weight: null, attrs: { [key]: "attr" } },
    ],
    facets: {
      [key]: { nested: "facet-name" },
      f: { [key]: "map-key", items: [{ [key]: "seq-map-key" }] },
    },
  });
  const text = nodeToMarkdown(node);
  const back = nodeFromMarkdown(text);
  expect(back.uid).toBe(node.uid);
  expect(back.title).toBe(node.title);
  expect(back.relations).toEqual(node.relations);
  expect(back.facets).toEqual(node.facets);
  expect(text.includes("\n    ? ")).toBe(explicit);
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

it.each([" ", "\n"])("reads a block scalar holding a long run of %j in linear time", (blank) => {
  const run = blank.repeat(200_000);
  const text = `---\nid: k:a\nuid: u\nkind: k\ntitle: |2-\n  T\n${run}  y\n---\n`;
  const start = performance.now();
  expect(nodeFromMarkdown(text).title).toBe(`T\n${run}y`);
  expect(performance.now() - start).toBeLessThan(2000);
});

describe("the value ending the frontmatter", () => {
  it.each(LAST_VALUES)("round-trips %j", (value) => {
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
