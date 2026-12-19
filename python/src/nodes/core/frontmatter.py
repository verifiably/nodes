from __future__ import annotations

import re
from collections.abc import Hashable
from datetime import date
from typing import Any

import yaml
from pydantic import ValidationError as PydanticValidationError
# libyaml is the parse floor's scanner (STANDARD §4.2): a PyYAML built without it fails
# here, at import, not on the first parse.
from yaml import CSafeLoader
from yaml.events import CollectionEndEvent, CollectionStartEvent, ScalarEvent
from yaml.nodes import MappingNode, ScalarNode
from yaml.nodes import Node as Node_
from yaml.tokens import (
    AliasToken,
    AnchorToken,
    FlowEntryToken,
    FlowMappingEndToken,
    FlowMappingStartToken,
    FlowSequenceEndToken,
    FlowSequenceStartToken,
    KeyToken,
    ScalarToken,
    TagToken,
    ValueToken,
)

from nodes.core.errors import ValidationError
from nodes.core.node import Node, NodeMetadata
from nodes.core.relations import RELATES_TO, Relation, relates_to

__all__ = ["node_from_bytes", "node_from_markdown", "node_to_markdown", "split_frontmatter"]

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SURROGATE = re.compile("[\ud800-\udfff]")

# Raw characters the two languages' parsers read differently (STANDARD §4.2). Both
# writers escape them in a double-quoted string.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\ufffe\uffff]")

# Refused on the source text, before parsing: each pattern with its reason. The text is
# searched with a line feed put before it, so a leading `\n` finds the start of any line.
_REFUSED_SOURCE = (
    # libyaml skips U+FEFF at the start of any line; TypeScript's `yaml` does not.
    (re.compile("\n\ufeff"), "a frontmatter line begins with U+FEFF"),
    (_CONTROL, "a raw control character or line separator is not allowed; escape it in double quotes"),
    (re.compile("\r(?!\n)"), "a carriage return without a line feed is not allowed"),
    (re.compile("\n *\t"), "a tab in a line's leading whitespace is not allowed"),
    (
        re.compile(r"\n(?:%|(?:---|\.\.\.)(?:[ \t\r\n]|$))"),
        "a directive or document marker is not allowed inside the frontmatter",
    ),
)

_YAML_TAG = "tag:yaml.org,2002:"
# The plain scalars YAML 1.1 (PyYAML) and YAML 1.2 (TypeScript's `yaml`) read as the same
# null, boolean or number.
_SHARED_SCALAR = re.compile(
    r"~?|null|Null|NULL|true|True|TRUE|false|False|FALSE"
    r"|(?P<int>[-+]?(?:0|[1-9][0-9]*)|0x[0-9a-fA-F]+)"
    r"|[-+]?[0-9]+\.[0-9]*(?:[eE][-+][0-9]+)?|\.[0-9]+(?:[eE][-+][0-9]+)?"
    r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"
)
# Numbers only YAML 1.2 reads; PyYAML reads them as strings. Any other number, boolean or
# timestamp outside `_SHARED_SCALAR` is one PyYAML resolves itself.
_YAML_12_NUMBER = re.compile(r"0o[0-7]+|[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
_YAML_12_TAG = "tag:verifiably,2026:yaml-1.2-number"
_MAX_INTEGER = 2**53 - 1
_MAX_NESTING_DEPTH = 64
_MAX_SIMPLE_KEY_LEN = 1024
_TOO_DEEP = f"collections are nested more than {_MAX_NESTING_DEPTH} levels deep"


def _malformed(message: str) -> ValidationError:
    return ValidationError(f"malformed frontmatter: {message}")


class _StrictLoader(CSafeLoader):
    """`CSafeLoader` that reads an unquoted date or timestamp as the string written, and
    refuses the other plain scalars TypeScript's `yaml` reads as another value, the merge
    key, and a key repeated within a mapping (STANDARD §4.2). A subclass, so the loader
    other code uses is unchanged."""

    def resolve(self, kind: type[Node_], value: str | None, implicit: Any) -> str:
        tag = super().resolve(kind, value, implicit)
        if kind is not ScalarNode or tag == f"{_YAML_TAG}str":
            return tag
        assert value is not None  # a scalar node always has a value
        if tag == f"{_YAML_TAG}merge":
            raise _malformed("a plain << (the YAML merge key) is not allowed")
        if tag == f"{_YAML_TAG}timestamp":
            return f"{_YAML_TAG}str"  # as TypeScript reads it, and as `projection.v1` holds it
        shared = _SHARED_SCALAR.fullmatch(value)
        if shared is None:
            raise _ambiguous(value)
        if shared["int"] and abs(int(value, 16 if "x" in value else 10)) > _MAX_INTEGER:
            raise _ambiguous(value)
        return tag

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        if isinstance(node, MappingNode):
            seen: set[Hashable] = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                # An unhashable key is left to the construction below, which refuses it.
                if isinstance(key, Hashable):
                    if key in seen:
                        raise _malformed(f"mapping key {key!r} is repeated (line {key_node.start_mark.line + 1})")
                    seen.add(key)
        return super().construct_mapping(node, deep=deep)


class _PortableDumper(yaml.SafeDumper):
    """`SafeDumper` whose strings read back as strings in both languages."""

    def represent_portable_str(self, data: str) -> ScalarNode:
        # PyYAML would write a raw NEL, LS or PS inside single quotes.
        return self.represent_scalar(f"{_YAML_TAG}str", data, style='"' if _CONTROL.search(data) else None)

    def check_simple_key(self) -> bool:
        if not super().check_simple_key():
            return False
        if isinstance(self.event, ScalarEvent) and self.choose_scalar_style() == '"':
            assert self.analysis is not None
            return self._double_quoted_width(self.analysis.scalar) <= _MAX_SIMPLE_KEY_LEN
        return True

    def _double_quoted_width(self, text: str) -> int:
        # Mirror `Emitter.write_double_quoted(..., split=False)` so astral `\UXXXXXXXX`
        # escapes on <128-char keys cannot push an implicit key past 1024 characters.
        width = 2
        for ch in text:
            if ch in '"\\\x85\u2028\u2029\ufeff' or not (
                "\x20" <= ch <= "\x7e"
                or (self.allow_unicode and ("\xa0" <= ch <= "\ud7ff" or "\ue000" <= ch <= "\ufffd"))
            ):
                if ch in self.ESCAPE_REPLACEMENTS:
                    width += 2
                elif ch <= "\xff":
                    width += 4
                elif ch <= "\uffff":
                    width += 6
                else:
                    width += 10
            else:
                width += 1
        return width


_PortableDumper.add_representer(str, _PortableDumper.represent_portable_str)
# The loader refuses a plain scalar with this tag, and the dumper quotes a string that
# would resolve to it.
for _schema in (_StrictLoader, _PortableDumper):
    _schema.add_implicit_resolver(_YAML_12_TAG, re.compile(f"^(?:{_YAML_12_NUMBER.pattern})$"), list("-+.0123456789"))


def _ambiguous(value: str) -> ValidationError:
    return _malformed(f"the plain scalar {value!r} reads differently across YAML versions; quote it, or respell it")


# Where one of the tokens `_refuse_unportable_tokens` refuses may stand: a tag, an anchor
# or alias name run into another character, a `#` run into a token, a block scalar header
# with an indentation digit, a flow scalar opening with `?` or `:`, an escaped line break
# before a blank line. Plain anchors do not match, so ordinary documents scan once.
# Whitespace is spelled out: `\s` also matches U+00A0 and others YAML reads as text.
_MAYBE_UNPORTABLE_TOKEN = re.compile(
    r"!(?<![^ \t\r\n\[{,:]!)|[&*][0-9A-Za-z_-]+[^ \t\r\n,\]}0-9A-Za-z_-]|[|>][-+]?(?:[1-9]|#)|[\"'\[\]{},]#"
    r"|[ \t\r\n\[{,][?:][^ \t\r\n,\[\]{}]|\\\r?\n *\r?\n"
)
# The backslash is itself unescaped: an even run before it is escaped backslashes.
_ESCAPED_BREAK_BEFORE_BLANK = re.compile(r"(?<!\\)(?:\\\\)*\\\r?\n *\r?\n")
_BLOCK_HEADER = re.compile(r"[|>][-+1-9]*")
_BLANKS = re.compile(r"[ \r\n]*")
_SPACES_LINE = re.compile(r"\n +\r?\n")
_FLOW_TOKENS = (FlowSequenceStartToken, FlowSequenceEndToken, FlowMappingStartToken, FlowMappingEndToken, FlowEntryToken)


def _refuse_unportable_tokens(source: str) -> None:
    """Refuse the tokens libyaml accepts and TypeScript's `yaml` refuses or reads
    differently: every explicit tag but `!!str`, an anchor or alias name run into the next
    token, a comment run into the token before it, a block scalar with an indentation
    indicator whose last line is spaces, which `yaml` drops, a flow scalar opening with
    `?` or `:`, where libyaml splits off the indicator, and an escaped line break before a
    blank line, which `yaml` folds to a space."""
    json_key = False  # whether a `:` may touch its value, as in `{"a":1}`
    for token in yaml.scan(source, Loader=CSafeLoader):
        end = token.end_mark.index
        if isinstance(token, TagToken):
            if "".join(part or "" for part in token.value) not in ("!!str", f"{_YAML_TAG}str"):
                raise _malformed("the only explicit tag allowed is !!str")
        elif isinstance(token, (AnchorToken, AliasToken)):
            if source[end : end + 1].strip(" \t\r\n") not in ("", ",", "]", "}"):
                raise _malformed(f"the anchor or alias name {token.value!r} must end at whitespace")
        elif isinstance(token, ScalarToken) and token.style in ("|", ">"):
            header = _BLOCK_HEADER.match(source, token.start_mark.index)
            assert header is not None  # the token starts at its header
            blanks = _BLANKS.match(source, len(source[:end].rstrip(" \r\n")))
            assert blanks is not None  # it matches the empty string
            if any(c.isdigit() for c in header[0]) and _SPACES_LINE.search(blanks[0]):
                raise _malformed("a block scalar with an indentation indicator ends in a line of spaces")
            end = header.end()
        elif isinstance(token, ScalarToken) and token.style == '"':
            if _ESCAPED_BREAK_BEFORE_BLANK.search(source, token.start_mark.index, end):
                raise _malformed("an escaped line break is followed by a blank line")
        elif isinstance(token, (KeyToken, ValueToken)):
            # An implicit key's token is empty; a block indicator is followed by a space.
            touching = end > token.start_mark.index and source[end : end + 1].strip(" \t\r\n") not in ("", ",", "[", "]", "{", "}")
            if touching and not json_key:
                raise _malformed("a plain scalar in a flow collection begins with : or ?; quote it")
            continue
        json_key = isinstance(token, (FlowSequenceEndToken, FlowMappingEndToken)) or (
            isinstance(token, ScalarToken) and not token.plain
        )
        if not (isinstance(token, _FLOW_TOKENS) or isinstance(token, ScalarToken) and not token.plain):
            continue
        if source[end : end + 1] == "#":
            raise _malformed("a comment needs a space before its #")


def _refuse_deep_nesting(source: str) -> None:
    """Refuse collection nesting past `_MAX_NESTING_DEPTH` before `CSafeLoader` composes
    on the C stack. Every collection consumes at least one `[`, `{`, `-`, `?` or `:`, so
    a block with at most `_MAX_NESTING_DEPTH` of them cannot exceed the limit."""
    if sum(source.count(c) for c in "[{:-?") <= _MAX_NESTING_DEPTH:
        return
    depth = 0
    events = yaml.parse(source, Loader=CSafeLoader)
    try:
        for event in events:
            if isinstance(event, CollectionStartEvent):
                depth += 1
                if depth > _MAX_NESTING_DEPTH:
                    raise _malformed(_TOO_DEEP)
            elif isinstance(event, CollectionEndEvent):
                depth -= 1
    finally:
        events.close()


def split_frontmatter(text: str) -> tuple[dict, str]:
    """Split a document into its frontmatter mapping and body. A document without a
    frontmatter block yields `{}`; invalid YAML or a non-mapping block is malformed."""
    if text.startswith("---\r\n"):
        nl = "\r\n"
    elif text.startswith("---\n"):
        nl = "\n"
    else:
        return {}, text
    rest = text[len("---") + len(nl):]
    sep = f"{nl}---{nl}"
    idx = rest.find(sep)
    if idx == -1:
        return {}, text
    # The line break before the closing `---` ends the last line (STANDARD §4.2).
    source = rest[: idx + len(nl)]
    lines = f"\n{source}"
    for pattern, reason in _REFUSED_SOURCE:
        if pattern.search(lines):
            raise _malformed(reason)
    try:
        _refuse_deep_nesting(source)
        if _MAYBE_UNPORTABLE_TOKEN.search(source):
            _refuse_unportable_tokens(source)
        # libyaml refuses every surrogate code point, raw or escaped (STANDARD §4.2); a
        # raw one surfaces as UnicodeEncodeError, a ValueError.
        fm = yaml.load(source, Loader=_StrictLoader)
        if fm is None:
            fm = {}
        if not isinstance(fm, dict):
            raise _malformed("frontmatter must be a mapping")
        _require_string_keys(fm)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValidationError(f"invalid frontmatter YAML: {exc}") from exc
    return fm, rest[idx + len(sep):]


def _require_string_keys(
    value: object,
    path: set[int] | None = None,
    depth: int = 0,
    memo: dict[int, int] | None = None,
) -> int:
    """Every mapping key at any depth is a string; YAML admits other scalars, the
    boundary does not (TypeScript's object keys would silently stringify them). A
    cyclic alias is malformed; `path` holds the ids of the containers being walked,
    so a container reused on a sibling branch (a shared alias) is legal. `memo`
    caches each verified container's collection height so shared aliases validate in
    linear time while bounding resolved nesting at `_MAX_NESTING_DEPTH`."""
    if not isinstance(value, (dict, list)):
        return 0
    path = path if path is not None else set()
    memo = memo if memo is not None else {}
    obj_id = id(value)
    if obj_id in path:
        raise _malformed("frontmatter contains a cyclic alias")
    cached = memo.get(obj_id)
    if cached is not None:
        if depth + cached > _MAX_NESTING_DEPTH:
            raise _malformed(_TOO_DEEP)
        return cached
    next_depth = depth + 1
    if next_depth > _MAX_NESTING_DEPTH:
        raise _malformed(_TOO_DEEP)
    path.add(obj_id)
    max_child = 0
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _malformed(f"mapping key {key!r} must be a string")
            child_h = _require_string_keys(item, path, next_depth, memo)
            if child_h > max_child:
                max_child = child_h
    else:
        for item in value:
            child_h = _require_string_keys(item, path, next_depth, memo)
            if child_h > max_child:
                max_child = child_h
    path.remove(obj_id)
    height = 1 + max_child
    memo[obj_id] = height
    return height


def _require_str(fm: dict, name: str) -> str:
    value = fm.get(name)
    if not isinstance(value, str):
        raise _malformed(f"{name!r} must be a string")
    return value


def _optional_list(fm: dict, name: str, element: type, label: str) -> list:
    if name not in fm:
        return []
    value = fm[name]
    if not isinstance(value, list):
        raise _malformed(f"{name!r} must be a list")
    for item in value:
        if not isinstance(item, element):
            raise _malformed(f"{name!r} entries must be {label}")
    return value


def _date_field(name: str, value: object) -> date:
    # The one conversion at the boundary, from the ISO string.
    if isinstance(value, str) and _DATE_RE.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise _malformed(f"{name!r} is not a real calendar date") from exc
    raise _malformed(f"{name!r} must be a YYYY-MM-DD date")


def _relation_from_row(row: dict, container_id: str) -> Relation:
    source = row.get("source", container_id)
    predicate = row.get("predicate")
    target = row.get("target")
    if not isinstance(source, str):
        raise _malformed("relation 'source' must be a string")
    if not isinstance(predicate, str):
        raise _malformed("relation 'predicate' must be a string")
    if not isinstance(target, str):
        raise _malformed("relation 'target' must be a string")
    directed = row.get("directed", True)
    if not isinstance(directed, bool):
        raise _malformed("relation 'directed' must be a boolean")
    weight = row.get("weight")
    if weight is not None and (isinstance(weight, bool) or not isinstance(weight, (int, float))):
        raise _malformed("relation 'weight' must be a number or null")
    attrs = row.get("attrs", {})
    if not isinstance(attrs, dict):
        raise _malformed("relation 'attrs' must be a mapping")
    try:
        return Relation(source=source, predicate=predicate, target=target, directed=directed, weight=weight, attrs=attrs)
    except PydanticValidationError as exc:
        raise _malformed(f"relation: {exc.errors()[0]['msg']}") from exc


def node_from_markdown(text: str) -> Node:
    """The boundary parser. Every malformed input leaves as the kernel `ValidationError`;
    types are exact — nothing is coerced."""
    fm, body = split_frontmatter(text)
    missing = [k for k in ("id", "uid", "kind", "title") if k not in fm]
    if missing:
        raise ValidationError(f"frontmatter missing required field(s): {missing}")
    node_id = _require_str(fm, "id")
    relations = [relates_to(node_id, ref) for ref in _optional_list(fm, "related", str, "strings")]
    relations += [_relation_from_row(row, node_id) for row in _optional_list(fm, "relations", dict, "mappings")]
    facets = fm["facets"] if "facets" in fm else {}  # absence defaults; null does not
    if not isinstance(facets, dict) or any(not isinstance(v, dict) for v in facets.values()):
        raise _malformed("'facets' must be a mapping of mappings")
    meta: dict[str, Any] = {}
    for name in ("created", "updated"):
        if name in fm:
            meta[name] = _date_field(name, fm[name])
    if "version" in fm:
        version = fm["version"]
        if isinstance(version, bool) or not isinstance(version, int):
            raise _malformed("'version' must be an integer")
        meta["version"] = version
    try:
        return Node(
            id=node_id,
            uid=_require_str(fm, "uid"),
            kind=_require_str(fm, "kind"),
            title=_require_str(fm, "title"),
            body=body,
            metadata=NodeMetadata(**meta),
            relations=relations,
            facets=facets,
            deprecated_ids=_optional_list(fm, "deprecated_ids", str, "strings"),
        )
    except PydanticValidationError as exc:
        raise _malformed(exc.errors()[0]["msg"]) from exc


def node_from_bytes(data: bytes) -> Node:
    """Decode fatally, BOM preserved, then parse. A document begins with `---` at byte zero."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"document is not valid UTF-8: {exc}") from exc
    return node_from_markdown(text)


def _is_plain_relatesto(rel: Relation, node_id: str) -> bool:
    return (
        rel.predicate == RELATES_TO
        and rel.source == node_id
        and rel.directed is True
        and rel.weight is None
        and not rel.attrs
    )


def _refuse_unreadable(value: object, depth: int = 0, memo: dict[int, int] | None = None) -> int:
    """Refuse a value the readers would refuse or change (STANDARD §4.2), which PyYAML
    would write: a surrogate as an escape, a date unquoted, an integer past 2^53-1, or a
    collection nested past `_MAX_NESTING_DEPTH`."""
    if isinstance(value, str):
        if _SURROGATE.search(value):
            raise ValidationError("node cannot be written: a string holds a surrogate code point")
        return 0
    if isinstance(value, dict):
        memo = memo if memo is not None else {}
        obj_id = id(value)
        cached = memo.get(obj_id)
        if cached is not None:
            if depth + cached > _MAX_NESTING_DEPTH:
                raise ValidationError(f"node cannot be written: {_TOO_DEEP}")
            return cached
        next_depth = depth + 1
        if next_depth > _MAX_NESTING_DEPTH:
            raise ValidationError(f"node cannot be written: {_TOO_DEEP}")
        max_child = 0
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationError(f"node cannot be written: mapping key {key!r} is not a string")
            _refuse_unreadable(key, next_depth, memo)
            child_h = _refuse_unreadable(item, next_depth, memo)
            if child_h > max_child:
                max_child = child_h
        height = 1 + max_child
        memo[obj_id] = height
        return height
    if isinstance(value, (list, tuple)):
        memo = memo if memo is not None else {}
        obj_id = id(value)
        cached = memo.get(obj_id)
        if cached is not None:
            if depth + cached > _MAX_NESTING_DEPTH:
                raise ValidationError(f"node cannot be written: {_TOO_DEEP}")
            return cached
        next_depth = depth + 1
        if next_depth > _MAX_NESTING_DEPTH:
            raise ValidationError(f"node cannot be written: {_TOO_DEEP}")
        max_child = 0
        for item in value:
            child_h = _refuse_unreadable(item, next_depth, memo)
            if child_h > max_child:
                max_child = child_h
        height = 1 + max_child
        memo[obj_id] = height
        return height
    if isinstance(value, int) and abs(value) > _MAX_INTEGER:
        raise ValidationError(f"node cannot be written: the integer {value} is beyond 2^53-1")
    if value is not None and not isinstance(value, (int, float)):
        raise ValidationError(f"node cannot be written: {value!r} is not a frontmatter value")
    return 0


def node_to_markdown(node: Node) -> str:
    fm: dict[str, Any] = {"id": node.id, "uid": node.uid, "kind": node.kind, "title": node.title}
    if node.metadata.created is not None:
        fm["created"] = node.metadata.created
    if node.metadata.updated is not None:
        fm["updated"] = node.metadata.updated
    if node.metadata.version != 1:
        fm["version"] = node.metadata.version
    related = [r.target for r in node.relations if _is_plain_relatesto(r, node.id)]
    typed = [r.to_serialized(node.id) for r in node.relations if not _is_plain_relatesto(r, node.id)]
    if related:
        fm["related"] = related
    if typed:
        fm["relations"] = typed
    if node.facets:
        fm["facets"] = node.facets
    if node.deprecated_ids:
        fm["deprecated_ids"] = node.deprecated_ids
    _refuse_unreadable({name: value for name, value in fm.items() if name not in ("created", "updated")})
    # The dumper ends the mapping with one newline, which the closing rule reuses; any
    # wider strip would reach into the last value (a trailing U+00A0 or U+3000).
    yaml_text = yaml.dump(fm, Dumper=_PortableDumper, sort_keys=False, allow_unicode=True)
    return f"---\n{yaml_text}---\n{node.body}"
