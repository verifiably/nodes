import {
  CST,
  Document,
  type Scalar,
  type YAMLMap,
  type Node as YamlNode,
  isAlias,
  isMap,
  isScalar,
  isSeq,
  parseDocument,
  visit,
} from "yaml";
import { z } from "zod";
import { ValidationError } from "./errors.js";
import { type Node, makeNode } from "./node.js";
import { RELATES_TO, type Relation, fromSerialized, relatesTo, toSerialized } from "./relations.js";

const isString = (v: unknown): v is string => typeof v === "string";
const isMapping = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

/** Convert the typed-key tree to plain objects, refusing any non-string mapping key at
 * any depth (Python refuses the same; object keys would otherwise stringify silently)
 * and any cyclic alias. `path` holds the containers being walked, so a container
 * reused on a sibling branch (a shared alias) is legal. Objects are built through
 * `Object.fromEntries`, which defines own properties only — an assignment would let a
 * `__proto__` key reach the prototype setter. */
function plain(value: unknown, path: Set<object> = new Set()): unknown {
  if (!(value instanceof Map) && !Array.isArray(value)) return value;
  if (path.has(value)) throw new ValidationError("malformed frontmatter: frontmatter contains a cyclic alias");
  path.add(value);
  let out: unknown;
  if (value instanceof Map) {
    const entries: Array<[string, unknown]> = [];
    for (const [key, item] of value) {
      if (typeof key !== "string") {
        throw new ValidationError(`malformed frontmatter: mapping key ${JSON.stringify(key)} must be a string`);
      }
      entries.push([key, plain(item, path)]);
    }
    out = Object.fromEntries(entries);
  } else {
    out = value.map((item) => plain(item, path));
  }
  path.delete(value);
  return out;
}

const MERGE_TAG = "tag:yaml.org,2002:merge";

/** Whether PyYAML reads a node as the YAML merge tag: any node tagged `!!merge`, which
 * `yaml` expands; a plain `<<` key `yaml` resolved as its merge key, whose value is a
 * symbol (under a `%YAML 1.1` directive); or a `<<` that `yaml` reads as a string,
 * untagged and plain or under the non-specific `!`, which PyYAML resolves by content
 * even when quoted. */
function isMergeTag(node: YamlNode): boolean {
  if (node.tag === MERGE_TAG) return true;
  if (!isScalar(node)) return false;
  if (typeof node.value === "symbol") return true;
  if (node.value !== "<<") return false;
  return node.tag === "!" || (node.tag === undefined && node.type === "PLAIN");
}

/** Check mapping keys on the parsed document (STANDARD §4.2), before `toJS` could merge
 * or overwrite: refuse the merge tag and keys a mapping repeats, and keep an explicitly
 * tagged `<<` key the field it names. `yaml` refuses a repeated scalar key itself but
 * compares an alias key by identity, so here an alias key stands for the scalar it
 * names. One pass in document order, so an alias names the last anchor before it, as
 * `toJS` resolves it, and no alias subtree is expanded. */
function checkMappingKeys(doc: Document.Parsed): void {
  const anchors = new Map<string, YamlNode>();
  const keysByMap = new Map<YAMLMap, Set<unknown>>();
  visit(doc, {
    Node(_, node) {
      if (isMergeTag(node)) {
        throw new ValidationError("malformed frontmatter: a plain << or !!merge (the YAML merge tag) is not allowed");
      }
      if (!isAlias(node) && node.anchor !== undefined) anchors.set(node.anchor, node);
    },
    Pair(_, pair, path) {
      // Under `%YAML 1.1` `yaml` merges an unquoted `<<` key whatever its tag, where
      // PyYAML reads an explicitly tagged one (`!!str <<`) as the field `<<`. Marked
      // quoted, `toJS` reads it as a field too; the Node visitor still refuses a `! <<`.
      const literal = pair.key;
      if (isScalar(literal) && literal.value === "<<" && literal.type === "PLAIN" && literal.tag !== undefined) {
        literal.type = "QUOTE_DOUBLE";
      }
      const map = path.at(-1);
      const key = isAlias(pair.key) ? anchors.get(pair.key.source) : pair.key;
      if (!isMap(map) || !isScalar(key)) return;
      const keys = keysByMap.get(map) ?? new Set<unknown>();
      if (keys.has(key.value)) {
        throw new ValidationError(`malformed frontmatter: mapping key ${JSON.stringify(key.value)} is repeated`);
      }
      keys.add(key.value);
      keysByMap.set(map, keys);
    },
  });
}

/** No surrogate code point reaches a frontmatter string (STANDARD §4.2), as libyaml
 * refuses on the Python side. Under the `u` flag a well-formed pair is one astral code
 * point, so this matches only lone surrogates. */
const LONE_SURROGATE = /\p{Cs}/u;

/** libyaml skips U+FEFF at the start of any line; PyYAML's own reader and `yaml` do
 * not, so the parse floor refuses it there (STANDARD §4.2). */
const LINE_START_BOM = /(?:^|\n)\uFEFF/;

/** A line whose leading whitespace holds a tab. */
const TAB_LEADING_LINE = /(?:^|\n) *\t/;

// PyYAML's timestamp resolver also accepts an empty fractional part and wider offsets.
const PYYAML_TIMESTAMP =
  /^\d{4}-\d{1,2}-\d{1,2}(?:[Tt]|[ \t]+)\d{1,2}:\d{2}:\d{2}(?:\.\d*)?(?:[ \t]*(?:Z|[+-]\d{1,2}(?::\d{2})?))?$/;

/** The reader refuses every surrogate, so the writer must not emit one: `yaml` would
 * write a lone surrogate as a `\u` escape no kernel reads back. */
function refuseSurrogates(value: unknown): void {
  if (typeof value === "string") {
    if (LONE_SURROGATE.test(value)) {
      throw new ValidationError("node cannot be written: a string holds a surrogate code point");
    }
  } else if (Array.isArray(value)) {
    for (const item of value) refuseSurrogates(item);
  } else if (typeof value === "object" && value !== null) {
    for (const [key, item] of Object.entries(value)) {
      refuseSurrogates(key);
      refuseSurrogates(item);
    }
  }
}

/** Whether a double-quoted scalar's source holds a `\u` or `\U` escape naming a
 * surrogate, alone or as half of a pair `yaml` would otherwise join. */
function escapesSurrogate(raw: string): boolean {
  for (let i = 0; i < raw.length; i++) {
    if (raw[i] !== "\\") continue;
    const width = raw[i + 1] === "u" ? 4 : raw[i + 1] === "U" ? 8 : 0;
    const code = Number.parseInt(raw.slice(i + 2, i + 2 + width), 16);
    if (width > 0 && code >= 0xd800 && code <= 0xdfff) return true;
    i++; // the escaped character, so `\\` never starts an escape
  }
  return false;
}

export function splitFrontmatter(text: string): [Record<string, unknown>, string] {
  let nl: string;
  if (text.startsWith("---\r\n")) nl = "\r\n";
  else if (text.startsWith("---\n")) nl = "\n";
  else return [{}, text];

  const rest = text.slice(3 + nl.length);
  const sep = `${nl}---${nl}`;
  const idx = rest.indexOf(sep);
  if (idx === -1) return [{}, text];

  const source = rest.slice(0, idx);
  if (LINE_START_BOM.test(source)) {
    throw new ValidationError("malformed frontmatter: a frontmatter line begins with U+FEFF");
  }
  if (LONE_SURROGATE.test(source)) {
    throw new ValidationError("malformed frontmatter: frontmatter contains a surrogate code point");
  }
  const doc = parseDocument(source, { keepSourceTokens: true });
  // `yaml`'s default `uniqueKeys` reports a repeated scalar key among these errors.
  if (doc.errors.length > 0) {
    throw new ValidationError(`invalid frontmatter YAML: ${doc.errors[0].message}`);
  }
  checkMappingKeys(doc);
  visit(doc, {
    Scalar(_, node) {
      if (node.type !== "QUOTE_DOUBLE") return;
      if (!CST.isScalar(node.srcToken)) throw new Error("yaml kept no source token for a quoted scalar");
      if (escapesSurrogate(node.srcToken.source)) {
        throw new ValidationError("malformed frontmatter: a string escapes a surrogate code point");
      }
    },
  });
  let raw: unknown;
  try {
    // mapAsMap keeps key scalars typed, so a numeric key is visible; toJS also resolves
    // aliases and throws a raw ReferenceError on an undefined one — a document error.
    raw = doc.toJS({ mapAsMap: true });
  } catch (e) {
    throw new ValidationError(`invalid frontmatter YAML: ${(e as Error).message}`);
  }
  const fm = raw === null || raw === undefined ? {} : plain(raw);
  if (!isMapping(fm)) throw new ValidationError("malformed frontmatter: frontmatter must be a mapping");
  return [fm, rest.slice(idx + sep.length)];
}

export function nodeFromMarkdown(text: string): Node {
  const [fm, body] = splitFrontmatter(text);
  const missing = (["id", "uid", "kind", "title"] as const).filter((k) => !(k in fm));
  if (missing.length > 0) {
    throw new ValidationError(`frontmatter missing required field(s): ${JSON.stringify(missing)}`);
  }
  const nodeId = requireString(fm, "id");
  const relations: Relation[] = optionalList(fm, "related", isString, "strings").map((ref) => relatesTo(nodeId, ref));
  try {
    for (const row of optionalList(fm, "relations", isMapping, "mappings")) relations.push(fromSerialized(row, nodeId));
  } catch (e) {
    if (e instanceof z.ZodError) {
      throw new ValidationError(
        `malformed frontmatter: invalid relation in ${JSON.stringify(nodeId)}: ${e.issues.map((i) => i.message).join("; ")}`,
      );
    }
    throw e;
  }
  const facets = "facets" in fm ? fm.facets : {}; // absence defaults; null does not
  if (!isMapping(facets) || Object.values(facets).some((v) => !isMapping(v))) {
    throw new ValidationError("malformed frontmatter: 'facets' must be a mapping of mappings");
  }
  const metadata: { created?: string; updated?: string; version?: number } = {};
  for (const k of ["created", "updated"] as const) {
    if (!(k in fm)) continue;
    const value = fm[k];
    if (typeof value !== "string") throw new ValidationError(`malformed frontmatter: '${k}' must be a YYYY-MM-DD date`);
    metadata[k] = value;
  }
  if ("version" in fm) {
    if (typeof fm.version !== "number" || !Number.isInteger(fm.version)) {
      throw new ValidationError("malformed frontmatter: 'version' must be an integer");
    }
    metadata.version = fm.version;
  }
  return makeNode({
    id: nodeId,
    uid: requireString(fm, "uid"),
    kind: requireString(fm, "kind"),
    title: requireString(fm, "title"),
    body,
    metadata,
    relations,
    facets: facets as Record<string, Record<string, unknown>>,
    deprecatedIds: optionalList(fm, "deprecated_ids", isString, "strings"),
  });
}

function requireString(fm: Record<string, unknown>, name: string): string {
  const value = fm[name];
  if (typeof value !== "string") throw new ValidationError(`malformed frontmatter: '${name}' must be a string`);
  return value;
}

function optionalList<T>(fm: Record<string, unknown>, name: string, check: (v: unknown) => v is T, label: string): T[] {
  if (!(name in fm)) return [];
  const value = fm[name];
  if (!Array.isArray(value)) throw new ValidationError(`malformed frontmatter: '${name}' must be a list`);
  for (const item of value) {
    if (!check(item)) throw new ValidationError(`malformed frontmatter: '${name}' entries must be ${label}`);
  }
  return value as T[];
}

// Fatal on invalid UTF-8; the BOM is preserved so a BOM-prefixed document fails the
// `---`-at-byte-zero rule exactly as it does in Python.
const DECODER = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

export function nodeFromBytes(data: Uint8Array): Node {
  let text: string;
  try {
    text = DECODER.decode(data);
  } catch (e) {
    throw new ValidationError(`document is not valid UTF-8: ${(e as Error).message}`);
  }
  return nodeFromMarkdown(text);
}

function isPlainRelatesTo(rel: Relation, nodeId: string): boolean {
  return (
    rel.predicate === RELATES_TO &&
    rel.source === nodeId &&
    rel.directed === true &&
    rel.weight === null &&
    Object.keys(rel.attrs).length === 0
  );
}

function lastScalar(node: unknown): Scalar | null {
  if (isMap(node)) return lastScalar(node.items.at(-1)?.value);
  if (isSeq(node)) return lastScalar(node.items.at(-1));
  return isScalar(node) ? node : null;
}

export function nodeToMarkdown(node: Node): string {
  const fm: Record<string, unknown> = { id: node.id, uid: node.uid, kind: node.kind, title: node.title };
  if (node.metadata.created !== null) fm.created = node.metadata.created;
  if (node.metadata.updated !== null) fm.updated = node.metadata.updated;
  if (node.metadata.version !== 1) fm.version = node.metadata.version;

  const related = node.relations.filter((r) => isPlainRelatesTo(r, node.id)).map((r) => r.target);
  const typed = node.relations.filter((r) => !isPlainRelatesTo(r, node.id)).map((r) => toSerialized(r, node.id));
  if (related.length > 0) fm.related = related;
  if (typed.length > 0) fm.relations = typed;
  if (Object.keys(node.facets).length > 0) fm.facets = node.facets;
  if (node.deprecatedIds.length > 0) fm.deprecated_ids = node.deprecatedIds;

  refuseSurrogates(fm);
  const doc = new Document(fm, { sortMapEntries: false, compat: "yaml-1.1" });
  visit(doc, {
    Scalar(_, node) {
      const value = node.value;
      // Escape leading tabs for libyaml and quote PyYAML's implicit tags missed by compat.
      if (
        typeof value === "string" &&
        (TAB_LEADING_LINE.test(value) || value === "=" || PYYAML_TIMESTAMP.test(value))
      ) {
        node.type = "QUOTE_DOUBLE";
      }
    },
  });
  // The closing rule reuses the frontmatter's last line break, which a block scalar ending
  // it needs: libyaml reads `|` there without its final newline, and `|+` loses one.
  const last = lastScalar(doc.contents);
  if (last !== null && typeof last.value === "string" && last.value.endsWith("\n")) last.type = "QUOTE_DOUBLE";
  // JSON-style double quotes never fold: yaml 2.9's folding double-quoted emitter turns
  // a one-space line into a backslash and can split a surrogate pair.
  // toString ends the mapping with one newline, which the closing rule reuses; any wider
  // strip would reach into the last value (a trailing U+00A0 or U+3000).
  const yamlText = doc.toString({ doubleQuotedAsJSON: true });
  return `---\n${yamlText}---\n${node.body}`;
}
