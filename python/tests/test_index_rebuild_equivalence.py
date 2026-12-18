from __future__ import annotations

import json

from nodes.core.corpus import Corpus
from nodes.core.structural_index import Index
from nodes.core.node import Node
from nodes.core.relations import relates_to


def _relation_signature(out_ref) -> tuple | None:
    rel = out_ref.relation
    if rel is None:
        return None
    return (
        rel.source,
        rel.predicate,
        rel.target,
        rel.directed,
        rel.weight,
        json.dumps(rel.attrs, sort_keys=True, default=repr),
    )


def _out_ref_signature(out_ref) -> tuple:
    return (out_ref.ref, out_ref.role, _relation_signature(out_ref) or ())


def _normalize(index: Index) -> dict:
    return {
        "by_uid": {
            uid: (
                e.id,
                e.kind,
                tuple(sorted(e.deprecated_ids)),
                tuple(sorted(_out_ref_signature(o) for o in e.out_refs)),
            )
            for uid, e in index.by_uid.items()
        },
        "id_to_uid": dict(index.id_to_uid),
        "deprecated_to_uid": dict(index.deprecated_to_uid),
        "in_refs": {
            ref: sorted((r.source_uid, *_out_ref_signature(r.out_ref)) for r in rows)
            for ref, rows in index.in_refs.items()
        },
    }


def _dangling_refs(c: Corpus) -> list[tuple[str, str]]:
    return [(f.ref, f.detail) for f in c.check() if f.code == "dangling-ref"]


def _assert_equivalent(corpus: Corpus) -> None:
    fresh = Index.build(corpus.store.all_nodes())
    assert _normalize(corpus.index) == _normalize(fresh)


def test_rebuild_equivalence_through_mutation_sequence(tmp_path):
    c = Corpus(tmp_path)
    c.add(Node(id="topic:a", kind="topic", title="A", relations=[relates_to("topic:a", "topic:b")]))
    c.add(Node(id="topic:b", kind="topic", title="B"))
    c.add(Node(id="graph:g", kind="graph", title="G", facets={
        "membership": {"members": ["topic:a", "topic:b"]},
        "edges": {"edges": [{"source": "topic:a", "predicate": "to", "target": "topic:b"}]},
    }))
    _assert_equivalent(c)

    c.rename("topic:b", "topic:b2")  # creates deprecated id, rewrites referrers (A's relation, graph members/edges)
    _assert_equivalent(c)

    c.add(Node(id="topic:c", kind="topic", title="C", relations=[relates_to("topic:c", "topic:a")]))
    _assert_equivalent(c)

    c.delete("topic:a")  # strands inbound refs from topic:c and graph:g → must stay as dangling
    _assert_equivalent(c)
    assert ("topic:c", "topic:a") in _dangling_refs(c)  # topic:c still points at the deleted topic:a

    # re-adding the deleted id reconverges the previously-dangling refs
    c.add(Node(id="topic:a", kind="topic", title="A again"))
    _assert_equivalent(c)
    assert _dangling_refs(c) == []  # topic:c's relation to topic:a now resolves
    assert all(e.target_uid is not None for e in c.outbound("topic:c"))


def test_rebuild_equivalence_after_overwrite(tmp_path):
    c = Corpus(tmp_path)
    n = Node(id="topic:a", kind="topic", title="A", relations=[relates_to("topic:a", "topic:x")])
    c.add(n)
    n.relations = [relates_to("topic:a", "topic:y")]  # change outbound refs
    c.add(n)  # same uid+id overwrite
    _assert_equivalent(c)


def test_rename_visits_shared_buckets_linearly(tmp_path):
    c = Corpus(tmp_path)
    c.add(Node(id="topic:x", kind="topic", title="X", relations=[relates_to("topic:x", "topic:x")]))
    for i in range(16):
        ref = f"note:r{i}"
        c.add(Node(
            id=ref, uid=ref, kind="note", title=ref,
            relations=[relates_to(ref, "topic:x"), relates_to(ref, "topic:shared")],
            facets={"membership": {"members": ["topic:x", "topic:x"]}},
        ))
    c.add(Node(
        id="note:other", kind="note", title="Other",
        relations=[relates_to("note:other", "topic:shared"), relates_to("note:other", "topic:y")],
    ))
    c.flush_index()
    c = Corpus(tmp_path)

    # Count source reads across successive filters, even if the list itself is replaced.
    visits = 0

    class CountedRow:
        def __init__(self, row):
            self.row = row
            self.out_ref = row.out_ref

        @property
        def source_uid(self):
            nonlocal visits
            visits += 1
            return self.row.source_uid

    degree = len(c.index.in_refs["topic:x"])
    for key in ("topic:x", "topic:shared"):
        c.index.in_refs[key] = [CountedRow(r) for r in c.index.in_refs[key]]

    c.rename("topic:x", "topic:y")
    assert visits <= 3 * degree
    assert len(c.inbound("topic:y")) == 18
    _assert_equivalent(c)
    c.delete("note:other")  # remove a surviving row that may have moved
    c.rename("topic:y", "topic:z")
    _assert_equivalent(c)
