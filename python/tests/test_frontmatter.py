from __future__ import annotations

import json
import time
from datetime import date, datetime
from pathlib import Path

import pytest
import rfc8785

from nodes.core.errors import ValidationError
from nodes.core.frontmatter import node_from_bytes, node_from_markdown, node_to_markdown, split_frontmatter
from nodes.core.node import Node
from nodes.core.projection import to_canonical
from nodes.core.relations import Relation, relates_to


def test_split_no_frontmatter():
    fm, body = split_frontmatter("just text")
    assert fm == {} and body == "just text"


def test_split_parses_with_libyaml_not_the_pure_python_parser(monkeypatch):
    """libyaml is the parse floor's YAML (STANDARD §4.2), and several times faster on
    walks that parse thousands of blocks."""
    import yaml

    def pure_python(_stream):
        raise AssertionError("frontmatter went through yaml.safe_load")

    monkeypatch.setattr(yaml, "safe_load", pure_python)
    assert split_frontmatter("---\na: 1\n---\nbody") == ({"a": 1}, "body")


def test_parse_related_and_relations():
    text = (
        "---\n"
        "id: gene:PHF19\n"
        "uid: deadbeefdeadbeefdeadbeefdeadbeef\n"
        "kind: gene\n"
        "title: PHF19\n"
        "related: [topic:polycomb]\n"
        "relations:\n"
        "  - { predicate: interacts_with, target: gene:EZH2 }\n"
        "---\n"
        "PHF19 body.\n"
    )
    n = node_from_markdown(text)
    assert n.id == "gene:PHF19" and n.uid == "deadbeefdeadbeefdeadbeefdeadbeef"
    assert relates_to("gene:PHF19", "topic:polycomb") in n.relations
    assert Relation(source="gene:PHF19", predicate="interacts_with", target="gene:EZH2") in n.relations
    assert n.body == "PHF19 body.\n"


def test_body_preserves_whitespace_below_frontmatter():
    text = (
        "---\n"
        "id: topic:a\n"
        "uid: deadbeefdeadbeefdeadbeefdeadbeef\n"
        "kind: topic\n"
        "title: A\n"
        "---\n"
        "\n"
        "First paragraph.\n"
        "\n"
    )
    n = node_from_markdown(text)
    assert n.body == "\nFirst paragraph.\n\n"
    assert node_from_markdown(node_to_markdown(n)).body == n.body


def test_roundtrip_preserves_relations_and_facets():
    n = Node(
        id="gene:PHF19", kind="gene", title="PHF19",
        uid="deadbeefdeadbeefdeadbeefdeadbeef",
        relations=[
            relates_to("gene:PHF19", "topic:polycomb"),
            Relation(source="gene:PHF19", predicate="interacts_with", target="gene:EZH2"),
        ],
        facets={"bio-axes": {"primary_external_id": "HGNC:7296"}},
        body="PHF19 body.",
    )
    reparsed = node_from_markdown(node_to_markdown(n))
    assert reparsed.id == n.id
    assert reparsed.facets == n.facets
    assert set((r.predicate, r.target) for r in reparsed.relations) == \
        set((r.predicate, r.target) for r in n.relations)


def test_plain_relatesto_serializes_into_related_only():
    n = Node(id="topic:a", kind="topic", title="A",
             relations=[relates_to("topic:a", "topic:b")])
    md = node_to_markdown(n)
    assert "related:" in md
    assert "relations:" not in md


def test_missing_required_field_raises_validation_error():
    text = "---\nid: topic:a\nkind: topic\ntitle: A\n---\nbody\n"  # no uid
    with pytest.raises(ValidationError):
        node_from_markdown(text)


def test_split_is_line_anchored_and_preserves_body_rule():
    # A non-line-anchored opener must NOT be treated as frontmatter.
    fm, body = split_frontmatter("---foo\nbar: 1\n---\nx")
    assert fm == {} and body == "---foo\nbar: 1\n---\nx"

    # A horizontal rule inside the body is preserved verbatim.
    text = (
        "---\n"
        "id: topic:a\n"
        "uid: deadbeefdeadbeefdeadbeefdeadbeef\n"
        "kind: topic\n"
        "title: A\n"
        "---\n"
        "Intro.\n"
        "\n"
        "---\n"
        "\n"
        "After rule.\n"
    )
    fm, body = split_frontmatter(text)
    assert fm["id"] == "topic:a"
    assert body == "Intro.\n\n---\n\nAfter rule.\n"


MALFORMED = json.loads((Path(__file__).parents[2] / "fixtures/frontmatter.malformed.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("text", MALFORMED["rejected"], ids=lambda t: t.replace("\n", "|")[:48])
def test_malformed_frontmatter_is_a_kernel_validation_error(text):
    with pytest.raises(ValidationError):
        node_from_markdown(text)


@pytest.mark.parametrize("text", MALFORMED["accepted"], ids=lambda t: t.replace("\n", "|")[:48])
def test_wellformed_frontmatter_round_trips(text):
    node = node_from_markdown(text)
    assert to_canonical(node_from_markdown(node_to_markdown(node))) == to_canonical(node)


@pytest.mark.parametrize("text", MALFORMED["repeated_key"], ids=lambda t: t.replace("\n", "|")[:48])
def test_a_key_repeated_within_a_mapping_is_refused(text):
    """Refused before the later value replaces the earlier one, however the key is spelled."""
    with pytest.raises(ValidationError, match="is repeated"):
        node_from_markdown(text)


@pytest.mark.parametrize("text", MALFORMED["merge_key"], ids=lambda t: t.replace("\n", "|")[:48])
def test_a_merge_key_is_refused(text):
    """PyYAML expands `<<` where TypeScript reads a field: neither reading stands for both."""
    with pytest.raises(ValidationError, match="merge"):
        node_from_markdown(text)


@pytest.mark.parametrize(
    ("reason", "text"),
    [(reason, text) for reason, texts in MALFORMED["refused_by_rule"].items() for text in texts],
    ids=lambda v: ascii(v)[-48:],
)
def test_a_construct_the_languages_read_differently_is_refused_for_its_own_reason(reason, text):
    with pytest.raises(ValidationError, match=reason):
        node_from_markdown(text)


@pytest.mark.parametrize("case", MALFORMED["values"], ids=lambda c: ascii(c["text"])[-48:])
def test_both_languages_read_the_pinned_value(case):
    node = node_from_markdown(case["text"])
    # Canonical text, so `true` is not `1` and a float is not told from an equal integer.
    assert rfc8785.dumps(node.facets["f"]) == rfc8785.dumps(case["f"])
    assert node_from_markdown(node_to_markdown(node)).facets == node.facets


@pytest.mark.parametrize("key", ['"<<"', "'<<'", "!!str <<"])
def test_a_quoted_or_str_tagged_merge_token_is_an_ordinary_key(key):
    node = node_from_markdown(f'---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n    {key}: "<<"\n---\n')
    assert node.facets == {"f": {"<<": "<<"}}
    written = node_to_markdown(node)
    assert "\n    '<<': '<<'\n" in written
    assert node_from_markdown(written).facets == {"f": {"<<": "<<"}}


def test_unquoted_and_quoted_dates_parse_identically():
    a = node_from_markdown("---\nid: k:a\nuid: u\nkind: k\ntitle: T\ncreated: 2026-01-01\n---\n")
    b = node_from_markdown('---\nid: k:a\nuid: u\nkind: k\ntitle: T\ncreated: "2026-01-01"\n---\n')
    assert to_canonical(a) == to_canonical(b)


def test_invalid_utf8_is_a_validation_error_and_bom_is_preserved():
    with pytest.raises(ValidationError):
        node_from_bytes(b"---\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n\xff")
    with pytest.raises(ValidationError):
        node_from_bytes("﻿---\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n".encode("utf-8"))
    assert node_from_bytes(b"---\nid: k:a\nuid: u\nkind: k\ntitle: T\n---\n").id == "k:a"


@pytest.mark.parametrize("node", [
    Node(id="k:a", uid="u", kind="k", title="x\ud800"),
    Node(id="k:a", uid="u", kind="k", title="T", facets={"f": {"\udc00": 1}}),
], ids=["title", "facet-key"])
def test_writing_a_surrogate_is_a_validation_error(node):
    """The reader refuses every surrogate (STANDARD §4.2), so the writer must not emit one."""
    with pytest.raises(ValidationError):
        node_to_markdown(node)


@pytest.mark.parametrize(
    "value",
    [date(2026, 1, 1), datetime(2026, 1, 1), b"x", {"a"}, 2**53, -(2**53), {1: "x"}],
    ids=repr,
)
def test_writing_a_value_the_reader_refuses_is_a_validation_error(value):
    with pytest.raises(ValidationError, match="cannot be written"):
        node_to_markdown(Node(id="k:a", uid="u", kind="k", title="T", facets={"f": {"x": [value]}}))


def _nested_lists(levels: int) -> object:
    value: object = 1
    for _ in range(levels):
        value = [value]
    return value


def _nested_dicts(levels: int) -> dict[str, object]:
    value: object = 1
    for _ in range(levels):
        value = {"a": value}
    assert isinstance(value, dict)
    return value


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("closed-flow-seq-30k", f"x: {'[' * 30_000}1{']' * 30_000}"),
        ("tagged-and-flow-seq-30k", f"y: !!str a\n    x: {'[' * 30_000}1{']' * 30_000}"),
        ("unclosed-flow-seq-30k", f"x: {'[' * 30_000}"),
        ("flow-pair-15k", f"x: {'[a: ' * 15_000}1{']' * 15_000}"),
        ("block-seq-5k", f"x:\n    {'- ' * 5_000}1"),
        ("block-seq-3k-before-dedent", f"x:\n    {'- ' * 3_000}1\ntitle2: T2"),
        ("explicit-key-5k-before-dedent", f"x:\n    {'? ' * 5_000}1\ntitle2: T2"),
        (
            "block-map-3k-before-dedent",
            "\n".join(("" if i == 0 else "    " + "  " * i) + "m:" for i in range(3_000)) + " 1\ntitle2: T2",
        ),
    ],
    ids=lambda v: v if len(v) < 32 else "payload",
)
def test_deep_input_is_refused_before_composing(label, payload):
    doc = f"---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n    {payload}\n---\n"
    with pytest.raises(ValidationError, match="nested more than 64"):
        node_from_markdown(doc)


def test_writer_accepts_64_nested_collections_and_refuses_65():
    ok = Node(
        id="k:a",
        uid="u",
        kind="k",
        title="T",
        facets={"f": {"x": _nested_lists(61)}},
        relations=[Relation(source="k:a", predicate="p", target="k:b", attrs=_nested_dicts(61))],
    )
    reparsed = node_from_markdown(node_to_markdown(ok))
    assert reparsed.facets == ok.facets
    assert reparsed.relations == ok.relations

    with pytest.raises(ValidationError, match=r"cannot be written.*nested more than 64"):
        node_to_markdown(Node(id="k:a", uid="u", kind="k", title="T", facets={"f": {"x": _nested_lists(62)}}))
    with pytest.raises(ValidationError, match=r"cannot be written.*nested more than 64"):
        node_to_markdown(
            Node(
                id="k:a",
                uid="u",
                kind="k",
                title="T",
                relations=[Relation(source="k:a", predicate="p", target="k:b", attrs=_nested_dicts(62))],
            )
        )


def test_shared_reference_chain_and_diamond_aliases_respect_64_level_limit():
    shared: object = [1]
    facet: dict[str, object] = {"a0": shared}
    for i in range(1, 8):
        shared = [shared]
        facet[f"a{i}"] = shared
    node = Node(id="k:a", uid="u", kind="k", title="T", facets={"f": facet})
    assert node_from_markdown(node_to_markdown(node)).facets == node.facets

    diamond_lines = ["    a0: &a0 [1, 1]"] + [f"    a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 22)]
    diamond_ok = "---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n" + "\n".join(diamond_lines) + "\n---\n"
    start = time.perf_counter()
    parsed = node_from_markdown(diamond_ok)
    assert time.perf_counter() - start < 0.2
    assert len(parsed.facets["f"]["a21"]) == 2

    diamond_65 = (
        "---\nid: k:a\nuid: u\nkind: k\ntitle: T\nfacets:\n  f:\n"
        + "\n".join(diamond_lines)
        + f"\n    deep: {'[' * 40}*a21{']' * 40}\n---\n"
    )
    with pytest.raises(ValidationError, match="nested more than 64"):
        node_from_markdown(diamond_65)


FIXTURES = Path(__file__).parent.parent.parent / "fixtures"


def test_python_reads_ambiguous_scalars_and_keys_typescript_wrote():
    facets = json.loads((FIXTURES / "frontmatter.ambiguous-scalars.json").read_text(encoding="utf-8"))
    emitted = (FIXTURES / "frontmatter.ambiguous-scalars.ts-emit.md").read_text(encoding="utf-8")
    parsed = node_from_markdown(emitted)
    assert parsed.title == "yes"
    assert parsed.facets == facets


def test_preserves_committed_python_emission_of_ambiguous_scalars_and_keys():
    facets = json.loads((FIXTURES / "frontmatter.ambiguous-scalars.json").read_text(encoding="utf-8"))
    node = Node(id="topic:t", uid="u1", kind="topic", title="yes", facets=facets)
    emitted = node_to_markdown(node)
    assert emitted == (FIXTURES / "frontmatter.ambiguous-scalars.py-emit.md").read_text(encoding="utf-8")
    parsed = node_from_markdown(emitted)
    assert parsed.title == "yes"
    assert parsed.facets == facets


@pytest.mark.parametrize(
    ("label", "key", "explicit"),
    [
        ("exact-1024-nul", "\U0001f600" * 101 + "aaaaaaaaaa\x00", False),
        ("exact-1025-nul", "\U0001f600" * 101 + "aaaaaaaaaaa\x00", True),
        ("exact-1024-implicit", "\U0001f600" * 101 + "aaaaaaaa\x7f", False),
        ("exact-1025-explicit", "\U0001f600" * 101 + "aaaaaaaaa\x7f", True),
        ("exact-1024-fffe", "\U0001f600" * 101 + "aaaaaa\ufffe", False),
        ("exact-1025-fffe", "\U0001f600" * 101 + "aaaaaaa\ufffe", True),
        ("103-astral-del", "\U0001f600" * 103 + "\x7f", True),
        ("103-astral-c1", "\U0001f600" * 103 + "\x86", True),
        ("103-astral-ls", "\U0001f600" * 103 + "\u2028", True),
        ("102-astral-fffe", "\U0001f600" * 102 + "\ufffe", True),
        ("103-u10ffff", "\U0010ffff" * 103, True),
        ("103-astral-bom", "\U0001f600" * 103 + "\ufeff", True),
        ("180-del", "\x7f" * 180, True),
        ("1010a-ls-8b", "a" * 1010 + "\u2028" + "b" * 8, True),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 32 else "case",
)
def test_long_escaped_mapping_keys_round_trip_across_every_key_position(label, key, explicit):
    node = Node(
        id="k:a",
        uid="u\x7f1",
        kind="k",
        title="T\u20281",
        relations=[Relation(source="k:a", predicate="p", target="k:b", attrs={key: "attr"})],
        facets={
            key: {"nested": "facet-name"},
            "f": {key: "map-key", "items": [{key: "seq-map-key"}]},
        },
    )
    text = node_to_markdown(node)
    back = node_from_markdown(text)
    assert back.uid == node.uid
    assert back.title == node.title
    assert back.relations == node.relations
    assert back.facets == node.facets
    assert ("\n    ? " in text) is explicit


LAST_VALUES = json.loads((FIXTURES / "frontmatter.last-value.json").read_text(encoding="utf-8"))["values"]


def _last_value_nodes(value: str) -> list[tuple[str, Node]]:
    # The facet ends the frontmatter of the first node; the title ends the second's.
    return [
        ("facet", Node(id="k:a", uid="u", kind="k", title="T", facets={"f": {"x": value}})),
        ("title", Node(id="k:a", uid="u", kind="k", title=f"T{value}")),
    ]


def _last_value(node: Node, position: str) -> str:
    return node.facets["f"]["x"] if position == "facet" else node.title


def _emission() -> list[dict[str, str]]:
    return [
        {"position": position, "value": _last_value(node, position), "document": node_to_markdown(node)}
        for value in LAST_VALUES
        for position, node in _last_value_nodes(value)
    ]


@pytest.mark.parametrize("value", LAST_VALUES)
def test_the_value_ending_the_frontmatter_round_trips(value):
    for position, node in _last_value_nodes(value):
        assert _last_value(node_from_markdown(node_to_markdown(node)), position) == _last_value(node, position)


def test_the_committed_last_value_py_emission_is_current():
    # Regenerate-and-diff currency guard: on drift, rewrite the fixture from _emission().
    committed = json.loads((FIXTURES / "frontmatter.last-value.py-emit.json").read_text(encoding="utf-8"))
    assert committed == _emission()


def test_python_reads_the_last_values_typescript_wrote():
    emitted = json.loads((FIXTURES / "frontmatter.last-value.ts-emit.json").read_text(encoding="utf-8"))
    assert [(e["position"], e["value"]) for e in emitted] == [(e["position"], e["value"]) for e in _emission()]
    for entry in emitted:
        assert _last_value(node_from_markdown(entry["document"]), entry["position"]) == entry["value"]
