import {
  type CST,
  Document,
  Lexer,
  Parser,
  type Scalar,
  type ScalarTag,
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

const MAX_NESTING_DEPTH = 64;
const TOO_DEEP = `collections are nested more than ${MAX_NESTING_DEPTH} levels deep`;

interface PlainEntry {
  out: unknown;
  height: number;
}

/** Convert the typed-key tree to plain objects, refusing any non-string mapping key at
 * any depth (Python refuses the same; object keys would otherwise stringify silently),
 * any cyclic alias, and any alias-expanded collection nesting past `MAX_NESTING_DEPTH`.
 * `path` holds the containers being walked, so a container reused on a sibling branch (a
 * shared alias) is legal; `memo` caches each converted container and its collection
 * height so shared aliases validate in linear time. Objects are built through
 * `Object.fromEntries`, which defines own properties only — an assignment would let a
 * `__proto__` key reach the prototype setter. */
function plain(
  value: unknown,
  path: Set<object> = new Set(),
  depth = 0,
  memo: Map<object, PlainEntry> = new Map(),
): PlainEntry {
  if (!(value instanceof Map) && !Array.isArray(value)) return { out: value, height: 0 };
  if (path.has(value)) throw malformed("frontmatter contains a cyclic alias");
  const cached = memo.get(value);
  if (cached !== undefined) {
    if (depth + cached.height > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
    return cached;
  }
  const nextDepth = depth + 1;
  if (nextDepth > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
  path.add(value);
  let out: unknown;
  let maxChild = 0;
  if (value instanceof Map) {
    const entries: Array<[string, unknown]> = [];
    for (const [key, item] of value) {
      if (typeof key !== "string") {
        // A collection key may hold a cyclic alias, which JSON.stringify cannot render.
        const shown = typeof key === "object" && key !== null ? "a collection" : String(key);
        throw malformed(`mapping key ${shown} must be a string`);
      }
      const child = plain(item, path, nextDepth, memo);
      if (child.height > maxChild) maxChild = child.height;
      entries.push([key, child.out]);
    }
    out = Object.fromEntries(entries);
  } else {
    const items: unknown[] = [];
    for (const item of value) {
      const child = plain(item, path, nextDepth, memo);
      if (child.height > maxChild) maxChild = child.height;
      items.push(child.out);
    }
    out = items;
  }
  path.delete(value);
  const entry: PlainEntry = { out, height: 1 + maxChild };
  memo.set(value, entry);
  return entry;
}

// Raw characters the two languages' parsers read differently (STANDARD §4.2). Both
// writers escape them in a double-quoted string.
const CONTROL = /[\u2028\u2029\uFFFE\uFFFF]|(?![\t\n\r])\p{Cc}/u;
const CONTROL_GLOBAL = new RegExp(CONTROL, "gu");

/** No surrogate code point reaches a frontmatter string (STANDARD §4.2), as libyaml
 * refuses on the Python side. Under the `u` flag a well-formed pair is one astral code
 * point, so this matches only lone surrogates. */
const LONE_SURROGATE = /\p{Cs}/u;

/** Refused on the source text, before parsing: each pattern with its reason. */
const REFUSED_SOURCE: [RegExp, string][] = [
  // libyaml skips U+FEFF at the start of any line; PyYAML's own reader and `yaml` do not.
  [/(?:^|\n)\uFEFF/, "a frontmatter line begins with U+FEFF"],
  [CONTROL, "a raw control character or line separator is not allowed; escape it in double quotes"],
  [LONE_SURROGATE, "frontmatter contains a surrogate code point"],
  [/\r(?!\n)/, "a carriage return without a line feed is not allowed"],
  [/(?:^|\n) *\t/, "a tab in a line's leading whitespace is not allowed"],
  [
    /(?:^|\n)(?:%|(?:---|\.\.\.)(?:[ \t\r\n]|$))/,
    "a directive or document marker is not allowed inside the frontmatter",
  ],
];

const malformed = (message: string): ValidationError => new ValidationError(`malformed frontmatter: ${message}`);

/** The plain scalars YAML 1.1 (PyYAML) and YAML 1.2 (`yaml`) read as the same null,
 * boolean or number. */
const SHARED_SCALAR =
  /^(?:~?|null|Null|NULL|true|True|TRUE|false|False|FALSE|[-+]?(?:0|[1-9][0-9]*)|0x[0-9a-fA-F]+|[-+]?[0-9]+\.[0-9]*(?:[eE][-+][0-9]+)?|\.[0-9]+(?:[eE][-+][0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/;
const INTEGER = /^(?:[-+]?[0-9]+|0x[0-9a-fA-F]+)$/;
/** Plain scalars PyYAML resolves to a boolean, number, or its value tag, whether or
 * not `SHARED_SCALAR` holds them. The Python reader reads its timestamps as strings. */
const YAML_11_SCALAR =
  /^(?:yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF|=|[-+]?0b[01_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+|[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*)$/;

const ambiguous = (source: string): ValidationError =>
  malformed(
    `the plain scalar ${JSON.stringify(source)} reads differently across YAML versions; quote it, or respell it`,
  );

/** Refuse a plain scalar the two languages read as different values. */
function checkPlainScalar(node: Scalar): void {
  if (node.type !== "PLAIN" || node.tag !== undefined) return;
  const source = node.source ?? "";
  if (source === "<<") throw malformed("a plain << (the YAML merge key) is not allowed");
  if (SHARED_SCALAR.test(source)) {
    if (INTEGER.test(source) && !Number.isSafeInteger(node.value)) throw ambiguous(source);
  } else if (typeof node.value !== "string" || YAML_11_SCALAR.test(source)) {
    throw ambiguous(source);
  }
}

/** Whether a block indicator (`-`, `?`, or a `:` that starts its line) in a collection
 * item's tokens is followed on its line by a tab, which libyaml refuses. */
function tabAfterIndicator(tokens: CST.SourceToken[], startsLine: boolean): boolean {
  let fresh = startsLine;
  for (const [i, token] of tokens.entries()) {
    const next = tokens[i + 1];
    const indicator =
      token.type === "seq-item-ind" || token.type === "explicit-key-ind" || (token.type === "map-value-ind" && fresh);
    if (indicator && next?.type === "space" && next.source.includes("\t")) return true;
    if (token.type === "newline") fresh = true;
    else if (token.type !== "space") fresh = false;
  }
  return false;
}

/** Whether a block scalar has an indentation indicator and ends in a line of spaces, which
 * `yaml` then drops. Its token can stop before that line, so this reads the source. */
function dropsSpacesLine(node: YamlNode, source: string): boolean {
  if (!isScalar(node) || (node.type !== "BLOCK_LITERAL" && node.type !== "BLOCK_FOLDED") || !node.range) return false;
  const text = source.slice(node.range[0]);
  if (!/^[|>][-+]?[1-9]/.test(text)) return false;
  // Found by index: an end-anchored pattern takes quadratic time on a long blank run.
  let end = node.range[1];
  while (end > 0 && " \r\n".includes(source.charAt(end - 1))) end--;
  const blanks = /^[ \r\n]*/.exec(source.slice(end))?.[0] ?? "";
  return /\n +\r?\n/.test(blanks);
}

/** An escaped line break (its backslash not itself escaped) before a blank line: libyaml
 * keeps the blank line's break, `yaml` folds it to a space. */
const ESCAPED_BREAK_BEFORE_BLANK = /(?<!\\)(?:\\\\)*\\\r?\n *\r?\n/;

/** `yaml` ends a quoted scalar at a line indented too little, and takes an escaped quote
 * just before that line for the closing one, dropping the rest. */
const unclosed = (): ValidationError => malformed("a quoted scalar has no closing quote on an indented line");

/** Refuse what only a node's source token shows: a surrogate escape, an escaped line break
 * before a blank line, a quoted scalar cut short, a flow plain scalar opening with `:` or
 * `?`, and a tab after a block indicator. */
function checkSourceToken(token: CST.Token): void {
  switch (token.type) {
    case "double-quoted-scalar":
      if (escapesSurrogate(token.source)) throw malformed("a string escapes a surrogate code point");
      if (ESCAPED_BREAK_BEFORE_BLANK.test(token.source)) {
        throw malformed("an escaped line break is followed by a blank line");
      }
      if (/(?<!\\)(?:\\\\)*\\"$/.test(token.source)) throw unclosed();
      return;
    case "single-quoted-scalar":
      if (/(?<!')(?:'')+$/.test(token.source.slice(1))) throw unclosed();
      return;
    case "flow-collection":
      for (const { key, value } of token.items) {
        for (const item of [key, value]) {
          if (item?.type === "scalar" && /^[:?]/.test(item.source)) {
            throw malformed("a plain scalar in a flow collection begins with : or ?; quote it");
          }
        }
      }
      return;
    case "block-seq":
    case "block-map":
      for (const { start, sep = [], value } of token.items) {
        // `yaml` drops a sequence that follows an explicit key without a `:`.
        if (token.type === "block-map" && value && !sep.some((t) => t.type === "map-value-ind")) {
          throw malformed("a mapping value needs a : before it");
        }
        const explicit = start.some((t) => t.type === "explicit-key-ind");
        if (tabAfterIndicator(start, true) || tabAfterIndicator(sep, explicit)) {
          throw malformed("a tab after a block indicator (-, ? or :) is not allowed");
        }
      }
  }
}

/** The checks that need the parsed document (STANDARD §4.2), before `toJS` could
 * overwrite a key or drop a tag. `yaml` refuses a repeated scalar key itself but compares
 * an alias key by identity, so here an alias key stands for the scalar it names. One pass
 * in document order, where an anchor always precedes its aliases, and no alias subtree is
 * expanded. */
function checkDocument(doc: Document.Parsed, source: string): void {
  const anchors = new Map<string, YamlNode>();
  const keysByMap = new Map<YAMLMap, Set<unknown>>();
  const target = (node: unknown): unknown => (isAlias(node) ? anchors.get(node.source) : node);

  visit(doc, {
    Node(_, node) {
      const name = isAlias(node) ? node.source : node.anchor;
      if (name !== undefined && !/^[0-9A-Za-z_-]+$/.test(name)) {
        throw malformed(`the anchor or alias name ${JSON.stringify(name)} holds more than letters, digits, _ and -`);
      }
      if (isAlias(node)) return;
      if (node.tag !== undefined && !(isScalar(node) && node.tag === "tag:yaml.org,2002:str")) {
        throw malformed("the only explicit tag allowed is !!str, on a scalar");
      }
      if (name !== undefined) {
        if (anchors.has(name)) throw malformed(`the anchor ${JSON.stringify(name)} is defined twice`);
        anchors.set(name, node);
      }
      if (isScalar(node)) {
        checkPlainScalar(node);
        if (dropsSpacesLine(node, source)) {
          throw malformed("a block scalar with an indentation indicator ends in a line of spaces");
        }
      }
      if (node.srcToken !== undefined) checkSourceToken(node.srcToken);
      // An absent value and a pair standing alone in a flow sequence have no token.
      else if (isScalar(node) && node.type !== "PLAIN") throw new Error("yaml kept no source token for a scalar");
    },
    Pair(_, pair, path) {
      const map = path.at(-1);
      const key = target(pair.key);
      if (!isMap(map) || !isScalar(key)) return;
      const keys = keysByMap.get(map) ?? new Set<unknown>();
      if (keys.has(key.value)) throw malformed(`mapping key ${JSON.stringify(key.value)} is repeated`);
      keys.add(key.value);
      keysByMap.set(map, keys);
      if (map === doc.contents && key.value === "version") {
        const version = target(pair.value);
        if (isScalar(version) && typeof version.value === "number" && !INTEGER.test(version.source ?? "")) {
          throw malformed("'version' must be an integer");
        }
      }
    },
  });
}

/** A line whose leading whitespace holds a tab. */
const TAB_LEADING_LINE = /(?:^|\n) *\t/;
/** A line of spaces alone, which `yaml` writes in a block scalar neither reader recovers. */
const SPACE_ONLY_LINE = /(?:^|\n) +(?:\n|$)/;
/** A multi-line string beginning with a space. Past the line width `yaml` folds its first
 * line, which a folded scalar keeps as written, so both readers get an extra line break. */
const SPACE_LED_LINES = /^ .*\n/s;

// PyYAML's timestamp resolver also accepts an empty fractional part and wider offsets.
const PYYAML_TIMESTAMP =
  /^\d{4}-\d{1,2}-\d{1,2}(?:[Tt]|[ \t]+)\d{1,2}:\d{2}:\d{2}(?:\.\d*)?(?:[ \t]*(?:Z|[+-]\d{1,2}(?::\d{2})?))?$/;

/** Refuse a value the readers would refuse or change, which `yaml` would write: a
 * surrogate as a `\u` escape, a bigint past 2^53-1, an object such as a `Date` that
 * comes back as something else, or a collection nested past `MAX_NESTING_DEPTH`. */
function refuseUnreadable(value: unknown, depth = 0, memo: Map<object, number> = new Map()): number {
  if (typeof value === "string") {
    if (LONE_SURROGATE.test(value)) {
      throw new ValidationError("node cannot be written: a string holds a surrogate code point");
    }
    return 0;
  }
  if (Array.isArray(value)) {
    const cached = memo.get(value);
    if (cached !== undefined) {
      if (depth + cached > MAX_NESTING_DEPTH) {
        throw new ValidationError(`node cannot be written: ${TOO_DEEP}`);
      }
      return cached;
    }
    const nextDepth = depth + 1;
    if (nextDepth > MAX_NESTING_DEPTH) {
      throw new ValidationError(`node cannot be written: ${TOO_DEEP}`);
    }
    let maxChild = 0;
    for (const item of value) {
      const childH = refuseUnreadable(item, nextDepth, memo);
      if (childH > maxChild) maxChild = childH;
    }
    const height = 1 + maxChild;
    memo.set(value, height);
    return height;
  }
  if (typeof value === "object" && value !== null) {
    const prototype = Object.getPrototypeOf(value);
    if (prototype !== Object.prototype && prototype !== null) {
      throw new ValidationError(`node cannot be written: a ${prototype.constructor.name} is not a frontmatter value`);
    }
    const cached = memo.get(value);
    if (cached !== undefined) {
      if (depth + cached > MAX_NESTING_DEPTH) {
        throw new ValidationError(`node cannot be written: ${TOO_DEEP}`);
      }
      return cached;
    }
    const nextDepth = depth + 1;
    if (nextDepth > MAX_NESTING_DEPTH) {
      throw new ValidationError(`node cannot be written: ${TOO_DEEP}`);
    }
    let maxChild = 0;
    for (const [key, item] of Object.entries(value)) {
      refuseUnreadable(key, nextDepth, memo);
      const childH = refuseUnreadable(item, nextDepth, memo);
      if (childH > maxChild) maxChild = childH;
    }
    const height = 1 + maxChild;
    memo.set(value, height);
    return height;
  }
  if (typeof value === "bigint") {
    throw new ValidationError("node cannot be written: a bigint is not a frontmatter value");
  }
  return 0;
}

/** Numbers `yaml` would write in a form only YAML 1.2 reads (`1e-7`), or as an integer
 * past 2^53-1, written with the fraction and signed exponent both languages read. */
const EXPONENT_NUMBER: ScalarTag = {
  identify: (value) =>
    typeof value === "number" &&
    Number.isFinite(value) &&
    (String(value).includes("e") || (Number.isInteger(value) && !Number.isSafeInteger(value))),
  default: true,
  tag: "tag:yaml.org,2002:float",
  test: /(?!)/,
  resolve: Number,
  stringify: ({ value }) => (value as number).toExponential().replace(/^(-?\d)e/, "$1.0e"),
};

/** Strings holding characters a reader refuses raw (STANDARD §4.2), escaped inside the
 * scalar stringifier so `yaml` measures the final text against the 1024-character limit
 * on implicit mapping keys before choosing `key:` vs `? key`. */
const CONTROL_STRING: ScalarTag = {
  identify: (value) => typeof value === "string" && CONTROL.test(value),
  default: true,
  tag: "tag:yaml.org,2002:str",
  test: /(?!)/,
  resolve: String,
  stringify: ({ value }) =>
    JSON.stringify(value as string).replace(
      CONTROL_GLOBAL,
      (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`,
    ),
};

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

function mayExceedNestingDepth(source: string): boolean {
  let count = 0;
  for (let i = 0; i < source.length; i++) {
    const c = source.charCodeAt(i);
    // '[' (91), '{' (123), '-' (45), '?' (63), ':' (58)
    if ((c === 91 || c === 123 || c === 45 || c === 63 || c === 58) && ++count > MAX_NESTING_DEPTH) {
      return true;
    }
  }
  return false;
}

/** Refuse collection nesting past `MAX_NESTING_DEPTH` iteratively over the CST before
 * `parseDocument`'s recursive composer runs. `Lexer` feeds `Parser.next` one lexeme at a
 * time so open collections on `parser.stack` never grow deep enough for a subsequent
 * dedent's `this.pop()` generator recursion to overflow the call stack, and the CST walk
 * afterward also counts single-pair mappings inside flow sequences. Every collection
 * consumes at least one `[`, `{`, `-`, `?` or `:`, so blocks with at most
 * `MAX_NESTING_DEPTH` of them skip the pass. */
function refuseDeepNesting(source: string): void {
  if (!mayExceedNestingDepth(source)) return;
  const parser = new Parser();
  const stack: Array<[CST.Token | null | undefined, number]> = [];
  for (const lexeme of new Lexer().lex(source)) {
    for (const token of parser.next(lexeme)) stack.push([token, 0]);
    let openCollections = 0;
    for (const frame of parser.stack) {
      if (frame.type === "block-map" || frame.type === "block-seq" || frame.type === "flow-collection") {
        openCollections++;
        if (openCollections > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
      }
    }
  }
  for (const token of parser.end()) stack.push([token, 0]);
  while (stack.length > 0) {
    const entry = stack.pop();
    if (!entry || !entry[0]) continue;
    const [token, parentDepth] = entry;
    switch (token.type) {
      case "document":
        stack.push([token.value, parentDepth]);
        break;
      case "block-map": {
        const depth = parentDepth + 1;
        if (depth > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
        for (const item of token.items) stack.push([item.key, depth], [item.value, depth]);
        break;
      }
      case "block-seq": {
        const depth = parentDepth + 1;
        if (depth > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
        for (const item of token.items) stack.push([item.value, depth]);
        break;
      }
      case "flow-collection": {
        const depth = parentDepth + 1;
        if (depth > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
        const isSeq = token.start.source === "[";
        for (const item of token.items) {
          const pairInSeq =
            isSeq &&
            ((item.sep?.some((t) => t.type === "map-value-ind") ?? false) ||
              item.start.some((t) => t.type === "explicit-key-ind"));
          const itemDepth = pairInSeq ? depth + 1 : depth;
          if (itemDepth > MAX_NESTING_DEPTH) throw malformed(TOO_DEEP);
          stack.push([item.key, itemDepth], [item.value, itemDepth]);
        }
        break;
      }
    }
  }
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

  // The line break before the closing `---` ends the last line (STANDARD §4.2).
  const source = rest.slice(0, idx + nl.length);
  for (const [pattern, reason] of REFUSED_SOURCE) {
    if (pattern.test(source)) throw malformed(reason);
  }
  refuseDeepNesting(source);
  const doc = parseDocument(source, { keepSourceTokens: true });
  // `yaml`'s default `uniqueKeys` reports a repeated scalar key among these errors.
  if (doc.errors.length > 0) {
    throw new ValidationError(`invalid frontmatter YAML: ${doc.errors[0].message}`);
  }
  checkDocument(doc, source);
  let raw: unknown;
  try {
    // mapAsMap keeps key scalars typed, so a numeric key is visible; toJS also resolves
    // aliases and throws a raw ReferenceError on an undefined one — a document error.
    // maxAliasCount is disabled because yaml's default 2^k chain heuristic rejects valid
    // <=64-deep linear chains and writer emissions; plain() bounds depth with memoization.
    raw = doc.toJS({ mapAsMap: true, maxAliasCount: -1 });
  } catch (e) {
    throw new ValidationError(`invalid frontmatter YAML: ${(e as Error).message}`);
  }
  const fm = raw === null || raw === undefined ? {} : plain(raw).out;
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

  refuseUnreadable(fm);
  const doc = new Document(fm, {
    sortMapEntries: false,
    compat: "yaml-1.1",
    customTags: (tags) => [EXPONENT_NUMBER, CONTROL_STRING, ...tags],
  });
  visit(doc, {
    Scalar(_, node) {
      const value = node.value;
      // Quote block forms readers refuse or alter, and PyYAML's implicit tags missed by compat.
      if (
        typeof value === "string" &&
        (TAB_LEADING_LINE.test(value) ||
          SPACE_ONLY_LINE.test(value) ||
          SPACE_LED_LINES.test(value) ||
          value === "=" ||
          PYYAML_TIMESTAMP.test(value))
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
