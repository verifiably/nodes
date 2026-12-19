from __future__ import annotations

import json

import pytest

from nodes.core.corpus import Corpus
from nodes.core.errors import CollisionError, ValidationError
from nodes.core.frontmatter import node_to_markdown
from nodes.core.structural_index import Index
from nodes.core.node import Node
from nodes.core.relations import relates_to
from nodes.core.search import SearchIndex
from nodes.core.snapshot import (
    SNAPSHOT_SCHEMA_VERSION,
    ManifestEntry,
    hash_bytes,
    load_snapshot,
    snapshot_path,
    write_snapshot,
)


class TermEmbedder:
    cache_namespace = "term-v1"

    def embed(self, texts: list[str]) -> list[tuple[float, float]]:
        return [(1.0, 0.0) if "omega" in text else (0.0, 1.0) for text in texts]


def _seed(root) -> Corpus:
    c = Corpus(root)
    c.add(
        Node(
            id="topic:a",
            kind="topic",
            title="A",
            body="alpha gamma",
            relations=[relates_to("topic:a", "topic:b")],
        )
    )
    c.add(Node(id="topic:b", kind="topic", title="B", body="beta gamma"))
    return c


def _dangling_refs(c: Corpus) -> list[tuple[str, str]]:
    return [(f.ref, f.detail) for f in c.check() if f.code == "dangling-ref"]


def _results(c: Corpus) -> dict:
    return {
        "search_gamma": [(h.id, h.uid) for h in c.search("gamma")],
        "outbound_a": [(e.relation.target, e.target_uid) for e in c.outbound("topic:a")],
        "dangling": _dangling_refs(c),
    }


def _fresh_rebuild(root, embedder=None) -> Corpus:
    snapshot_path(root).unlink()
    return Corpus(root, embedder=embedder)


def _loaded_manifest(root) -> dict[str, ManifestEntry]:
    snap = load_snapshot(root, None)
    assert snap is not None
    return {m.path: m for m in snap.manifest}


def test_round_trip_matches_fresh_rebuild(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    assert snapshot_path(tmp_path).is_file()
    loaded = Corpus(tmp_path)  # loads + reconciles (no on-disk changes)
    fresh = _fresh_rebuild(tmp_path)
    assert _results(loaded) == _results(c)
    assert _results(loaded) == _results(fresh)


def test_construction_never_writes_snapshot(tmp_path):
    _seed(tmp_path)  # no flush
    assert not snapshot_path(tmp_path).is_file()
    Corpus(tmp_path)  # full rebuild, must not write
    assert not snapshot_path(tmp_path).is_file()


def test_reconcile_after_direct_disk_edit(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    # Edit topic/b.md directly on disk (content change, same uid/id).
    b_node = c.store.read_file("topic:b")
    b_node.body = "beta delta epsilon"
    c.store.path_for("topic:b").write_text(node_to_markdown(b_node), encoding="utf-8")
    reconciled = Corpus(tmp_path)
    assert [(h.id, h.uid) for h in reconciled.search("delta")] == [("topic:b", b_node.uid)]


def test_flush_index_uses_live_manifest_not_disk_rebuild(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    # Edit topic/b.md directly on disk, then flush the stale in-memory corpus.
    b_node = c.store.read_file("topic:b")
    b_node.body = "beta zeta"
    c.store.path_for("topic:b").write_text(node_to_markdown(b_node), encoding="utf-8")
    c.flush_index()
    reloaded = Corpus(tmp_path)
    assert [(h.id, h.uid) for h in reloaded.search("zeta")] == [("topic:b", b_node.uid)]


def test_delete_flush_writes_usable_manifest_matching_fresh_rebuild(tmp_path):
    c = _seed(tmp_path)
    c.delete("topic:a")
    c.flush_index()
    manifest = _loaded_manifest(tmp_path)
    assert set(manifest) == {"topic/b.md"}
    loaded = Corpus(tmp_path)
    fresh = _fresh_rebuild(tmp_path)
    assert [(h.id, h.uid) for h in loaded.search("gamma")] == [(h.id, h.uid) for h in fresh.search("gamma")]
    assert _dangling_refs(loaded) == _dangling_refs(fresh) == []


def test_rename_flush_writes_updated_manifest_matching_fresh_rebuild(tmp_path):
    c = _seed(tmp_path)
    renamed = c.rename("topic:b", "topic:c")
    c.flush_index()
    manifest = _loaded_manifest(tmp_path)
    assert set(manifest) == {"topic/a.md", "topic/c.md"}
    assert manifest["topic/a.md"].sha256 == hash_bytes(c.store.path_for("topic:a").read_bytes())
    assert manifest["topic/c.md"].sha256 == hash_bytes(c.store.path_for("topic:c").read_bytes())
    loaded = Corpus(tmp_path)
    assert [(e.relation.target, e.target_uid) for e in loaded.outbound("topic:a")] == [
        ("topic:c", renamed.uid)
    ]
    fresh = _fresh_rebuild(tmp_path)
    assert _results(loaded) == _results(fresh)


def test_rename_refreshes_search_for_externally_edited_referrer_before_manifest_record(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    loaded = Corpus(tmp_path)
    referrer = loaded.store.read_file("topic:a")
    referrer.body = "alpha gamma omega"
    loaded.store.path_for("topic:a").write_text(node_to_markdown(referrer), encoding="utf-8")
    loaded.rename("topic:b", "topic:c")
    loaded.flush_index()
    reloaded = Corpus(tmp_path)
    fresh = _fresh_rebuild(tmp_path)
    assert [(h.id, h.uid) for h in reloaded.search("omega")] == [
        (h.id, h.uid) for h in fresh.search("omega")
    ] == [("topic:a", referrer.uid)]


def test_rename_refreshes_vectors_for_externally_edited_referrer_before_manifest_record(tmp_path):
    embedder = TermEmbedder()
    c = Corpus(tmp_path, embedder=embedder)
    c.add(
        Node(
            id="topic:a",
            kind="topic",
            title="A",
            body="alpha gamma",
            relations=[relates_to("topic:a", "topic:b")],
        )
    )
    c.add(Node(id="topic:b", kind="topic", title="B", body="beta gamma"))
    c.flush_index()
    loaded = Corpus(tmp_path, embedder=embedder)
    referrer = loaded.store.read_file("topic:a")
    referrer.body = "alpha gamma omega"
    loaded.store.path_for("topic:a").write_text(node_to_markdown(referrer), encoding="utf-8")
    loaded.rename("topic:b", "topic:c")
    loaded.flush_index()
    reloaded = Corpus(tmp_path, embedder=embedder)
    fresh = _fresh_rebuild(tmp_path, embedder=embedder)
    reloaded_hit = reloaded.query_vector((1.0, 0.0), k=1)[0]
    fresh_hit = fresh.query_vector((1.0, 0.0), k=1)[0]
    assert (reloaded_hit.id, reloaded_hit.uid) == (fresh_hit.id, fresh_hit.uid) == ("topic:a", referrer.uid)
    assert reloaded_hit.score == pytest.approx(fresh_hit.score)
    assert reloaded_hit.score == pytest.approx(1.0)


def test_reconcile_added_and_deleted_files(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    # Delete a's file, add a new file, both directly on disk.
    c.store.path_for("topic:a").unlink()
    c.store.write_file(Node(id="topic:c", kind="topic", title="C", body="gamma"))
    reconciled = Corpus(tmp_path)
    ids = {h.id for h in reconciled.search("gamma")}
    assert ids == {"topic:b", "topic:c"}  # a gone, c present, b retained


def test_corrupt_snapshot_silently_rebuilds(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    snapshot_path(tmp_path).write_text("{garbage", encoding="utf-8")
    rebuilt = Corpus(tmp_path)  # must not raise
    assert _results(rebuilt) == _results(c)


def test_version_1_snapshot_rebuilds_malformed_membership_without_phantom_refs(tmp_path):
    c = Corpus(tmp_path)
    weird = c.add(
        Node(
            id="note:weird",
            kind="note",
            title="Weird",
            facets={"membership": {"members": "note:ghost"}},
        )
    )
    c.flush_index()
    path = snapshot_path(tmp_path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["version"] = 1
    entry = next(row for row in doc["structural"]["entries"] if row["uid"] == weird.uid)
    entry["structural_refs"] = [
        {"ref": char, "role": "membership_member"} for char in "note:ghost"
    ]
    path.write_text(json.dumps(doc), encoding="utf-8")

    rebuilt = Corpus(tmp_path)

    assert rebuilt.members("note:weird") == []
    assert [finding for finding in rebuilt.check() if finding.code == "dangling-member"] == []


def test_manifest_path_identity_mismatch_silently_rebuilds(tmp_path):
    c = Corpus(tmp_path)
    node = c.add(Node(id="topic:a", kind="topic", title="A", body="alpha"))
    ghost = Node(id="topic:b", kind="topic", uid="b" * 32, title="B", body="beta")
    write_snapshot(
        tmp_path,
        [
            ManifestEntry(
                path="topic/a.md",
                sha256=hash_bytes(c.store.path_for("topic:a").read_bytes()),
                uid=ghost.uid,
            )
        ],
        Index.build([ghost]),
        SearchIndex.build([ghost]),
        None,
    )

    rebuilt = Corpus(tmp_path)

    assert [(h.id, h.uid) for h in rebuilt.search("alpha")] == [("topic:a", node.uid)]
    assert rebuilt.search("beta") == []
    assert [n.id for n in rebuilt.all()] == ["topic:a"]


def test_malformed_corpus_file_propagates(tmp_path):
    _seed(tmp_path)
    c2 = Corpus(tmp_path)
    c2.flush_index()
    # Corrupt an actual corpus file (not the cache): construction must raise.
    c2.store.path_for("topic:a").write_text("---\nnot: valid node\n---\nbody", encoding="utf-8")
    with pytest.raises(Exception):
        Corpus(tmp_path)


def test_reconcile_uid_collision_raises(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    # Rewrite b.md so it claims a's uid -> duplicate uid on reconcile.
    a = c.store.read_file("topic:a")
    b = c.store.read_file("topic:b")
    b.uid = a.uid
    c.store.path_for("topic:b").write_text(node_to_markdown(b), encoding="utf-8")
    with pytest.raises(CollisionError):
        Corpus(tmp_path)


# The last snapshot schema written by a reader that kept a repeated key's last value.
LENIENT_SNAPSHOT_VERSION = 3


def _repeat_a_key(root, snapshot_version: int | None) -> None:
    """Seed topic:a and topic:b, then repeat a key in a.md. Given a version, a snapshot of
    that version already lists those exact bytes, as a reader that admitted them wrote it."""
    c = _seed(root)
    path = c.store.path_for("topic:a")
    repeated = path.read_text(encoding="utf-8").replace("title: A\n", "title: A\ntitle: A\n", 1)
    if snapshot_version is not None:
        c.flush_index()
    path.write_text(repeated, encoding="utf-8")
    if snapshot_version is None:
        return
    doc = json.loads(snapshot_path(root).read_text(encoding="utf-8"))
    doc["version"] = snapshot_version
    row = next(row for row in doc["manifest"] if row["path"] == "topic/a.md")
    row["sha256"] = hash_bytes(path.read_bytes())
    snapshot_path(root).write_text(json.dumps(doc), encoding="utf-8")


ADMITTED_BEFORE = pytest.mark.parametrize(
    "snapshot_version", [None, LENIENT_SNAPSHOT_VERSION], ids=["cold", "lenient-snapshot"]
)


@ADMITTED_BEFORE
def test_a_repeated_key_refuses_strict_construction(tmp_path, snapshot_version):
    _repeat_a_key(tmp_path, snapshot_version)
    with pytest.raises(ValidationError, match="is repeated"):
        Corpus(tmp_path)


@ADMITTED_BEFORE
def test_collecting_construction_excludes_a_repeated_key_beside_a_healthy_neighbour(tmp_path, snapshot_version):
    _repeat_a_key(tmp_path, snapshot_version)
    c = Corpus(tmp_path, mode="collecting")
    assert [(f.code, f.ref) for f in c.check() if f.code == "parse-error"] == [("parse-error", "topic/a.md")]
    assert [n.id for n in c.all()] == ["topic:b"]
    assert [h.id for h in c.search("gamma")] == ["topic:b"]


def test_a_current_snapshot_trusts_unchanged_bytes_without_decoding(tmp_path):
    """A warm open skips decoding an unchanged file, so a reader that refuses bytes it
    used to admit must advance SNAPSHOT_SCHEMA_VERSION for the refusal to reach them."""
    _repeat_a_key(tmp_path, SNAPSHOT_SCHEMA_VERSION)
    assert sorted(h.id for h in Corpus(tmp_path).search("gamma")) == ["topic:a", "topic:b"]


def test_a_v5_snapshot_caching_a_65_deep_document_is_discarded_and_refused(tmp_path):
    c = _seed(tmp_path)
    c.flush_index()
    path = c.store.path_for("topic:a")
    deep = path.read_text(encoding="utf-8").replace(
        "---\n", f"---\nfacets:\n  f:\n    x: {'[' * 62}1{']' * 62}\n", 1
    )
    path.write_text(deep, encoding="utf-8")
    doc = json.loads(snapshot_path(tmp_path).read_text(encoding="utf-8"))
    doc["version"] = 5
    row = next(row for row in doc["manifest"] if row["path"] == "topic/a.md")
    row["sha256"] = hash_bytes(path.read_bytes())
    snapshot_path(tmp_path).write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValidationError, match="nested more than 64"):
        Corpus(tmp_path)
