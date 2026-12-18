from __future__ import annotations

import pytest

from nodes.core.corpus import Corpus
from nodes.core.errors import EmbedderRequiredError
from nodes.core.node import Node
from nodes.core.relations import relates_to
from nodes.core.similarity import embed_text, text_hash
from tests._executors import RecordingExecutor


class DictEmbedder:
    def __init__(self, table, namespace="stub-v1"):
        self._table = table
        self.cache_namespace = namespace

    def embed(self, texts):
        return [self._table[t] for t in texts]


# Keys are embed_text == f"{title}\n\n{body}" for the in-memory and round-tripped nodes.
PET = (1.0, 0.0)
PET2 = (0.9, 0.1)
CAR = (0.0, 1.0)


def _embedder():
    # keyed by embed_text == "<title>\n\n<body>"
    return DictEmbedder(
        {
            "cat\n\nfeline": PET,
            "dog\n\ncanine": PET2,
            "car\n\nvehicle": CAR,
            "find pet": PET,
        }
    )


def _seed(c: Corpus) -> None:
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    c.add(Node(id="topic:dog", kind="topic", title="dog", body="canine"))
    c.add(Node(id="topic:car", kind="topic", title="car", body="vehicle"))


def test_disabled_without_embedder_raises_before_resolution(tmp_path):
    c = Corpus(tmp_path)  # no embedder
    with pytest.raises(EmbedderRequiredError):
        c.similar("topic:does-not-exist")  # raises BEFORE ref resolution
    with pytest.raises(EmbedderRequiredError):
        c.query_vector((1.0, 0.0))
    with pytest.raises(EmbedderRequiredError):
        c.similar_text("anything")


def test_similar_ranks_by_cosine(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    assert [h.id for h in c.similar("topic:cat")] == ["topic:dog", "topic:car"]


def test_query_vector_and_similar_text(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    assert [h.id for h in c.query_vector((1.0, 0.0), k=2)] == ["topic:cat", "topic:dog"]
    assert [h.id for h in c.similar_text("find pet", k=1)] == ["topic:cat"]


def test_similar_unknown_ref_raises_referror(tmp_path):
    from nodes.core.errors import RefError

    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    with pytest.raises(RefError):
        c.similar("topic:missing")


def test_index_current_after_delete_and_rebuild_from_disk(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    c.delete("topic:dog")
    assert [h.id for h in c.similar("topic:cat")] == ["topic:car"]
    fresh = Corpus(tmp_path, embedder=_embedder())  # rebuild from disk (warm cache)
    assert [h.id for h in fresh.similar("topic:cat")] == ["topic:car"]


def test_rename_refreshes_id_without_reembedding(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    c.rename("topic:cat", "topic:kitten")
    assert [h.id for h in c.query_vector((1.0, 0.0), k=1)] == ["topic:kitten"]


def _all_files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_failed_embedding_leaves_corpus_unmutated(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    files_before = _all_files(tmp_path)
    bad = Node(id="topic:bad", kind="topic", title="bad", body="missing")  # not in table
    with pytest.raises(KeyError):
        c.add(bad)
    # no file written on disk (neither node file nor vector cache), structural + search indexes unchanged
    assert not (tmp_path / "topic" / "bad.md").exists()
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:bad") is None
    assert c.search("bad") == []
    assert "topic:bad" not in [n.id for n in c.all()]


def test_failed_add_dim_mismatch_writes_neither_node_nor_cache(tmp_path):
    table = {
        "cat\n\nfeline": PET,
        "bad dim\n\nfresh": (1.0, 0.0, 0.0),
    }
    c = Corpus(tmp_path, embedder=DictEmbedder(table))
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    files_before = _all_files(tmp_path)

    bad = Node(id="topic:bad-dim", kind="topic", title="bad dim", body="fresh")
    cache_file = tmp_path / ".nodes-index" / "vectors" / "stub-v1" / f"{text_hash(embed_text(bad))}.json"

    with pytest.raises(ValueError):
        c.add(bad)

    assert not (tmp_path / "topic" / "bad-dim.md").exists()
    assert not cache_file.exists()
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:bad-dim") is None
    assert c.search("bad") == []
    assert [n.id for n in c.all()] == ["topic:cat"]

    # Repaired embedder succeeds on retry (no poisoned cache file persisted).
    table[embed_text(bad)] = CAR
    c.add(bad)
    assert (tmp_path / "topic" / "bad-dim.md").exists()
    assert cache_file.exists()


def test_failed_add_zero_norm_writes_neither_node_nor_cache(tmp_path):
    table = {
        "cat\n\nfeline": PET,
        "zero vec\n\nfresh": (0.0, 0.0),
    }
    c = Corpus(tmp_path, embedder=DictEmbedder(table))
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    files_before = _all_files(tmp_path)

    bad = Node(id="topic:zero", kind="topic", title="zero vec", body="fresh")
    cache_file = tmp_path / ".nodes-index" / "vectors" / "stub-v1" / f"{text_hash(embed_text(bad))}.json"

    with pytest.raises(ValueError):
        c.add(bad)

    assert not (tmp_path / "topic" / "zero.md").exists()
    assert not cache_file.exists()
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:zero") is None
    assert c.search("zero") == []
    assert [n.id for n in c.all()] == ["topic:cat"]

    # Repaired embedder succeeds on retry (no poisoned cache file persisted).
    table[embed_text(bad)] = CAR
    c.add(bad)
    assert (tmp_path / "topic" / "zero.md").exists()
    assert cache_file.exists()


def test_failed_add_zero_norm_on_empty_corpus_writes_no_files(tmp_path):
    bad = Node(id="topic:zero", kind="topic", title="zero empty", body="fresh")
    c = Corpus(tmp_path, embedder=DictEmbedder({embed_text(bad): (0.0, 0.0)}))
    with pytest.raises(ValueError):
        c.add(bad)
    assert list(tmp_path.rglob("*")) == []


@pytest.mark.parametrize("bad_vec", [(float("nan"), 1.0), (True, 1.0)])
def test_failed_add_nonfinite_or_bool_writes_neither_node_nor_cache(tmp_path, bad_vec):
    table = {
        "cat\n\nfeline": PET,
        "invalid vec\n\nfresh": bad_vec,
    }
    c = Corpus(tmp_path, embedder=DictEmbedder(table))
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    files_before = _all_files(tmp_path)

    bad = Node(id="topic:invalid", kind="topic", title="invalid vec", body="fresh")
    cache_file = tmp_path / ".nodes-index" / "vectors" / "stub-v1" / f"{text_hash(embed_text(bad))}.json"

    with pytest.raises(ValueError):
        c.add(bad)

    assert not (tmp_path / "topic" / "invalid.md").exists()
    assert not cache_file.exists()
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:invalid") is None
    assert c.search("invalid") == []
    assert [n.id for n in c.all()] == ["topic:cat"]


def test_failed_rename_vector_leaves_corpus_unmutated(tmp_path):
    c = Corpus(tmp_path, embedder=_embedder())
    _seed(c)
    # Force a namespace inconsistency so the vector prepare fails during rename —
    # after the in-memory rewrite + registry validation, before any disk write.
    c.embedder = DictEmbedder({}, namespace="other-model")
    with pytest.raises(ValueError):
        c.rename("topic:cat", "topic:kitten")
    assert c.index.resolve_uid("topic:cat") is not None
    assert c.index.resolve_uid("topic:kitten") is None
    assert [n.id for n in c.all()].count("topic:cat") == 1


def test_add_missing_prepared_vector_fails_before_execute(tmp_path, monkeypatch):
    executors: list[RecordingExecutor] = []

    def factory(root):
        ex = RecordingExecutor(root)
        executors.append(ex)
        return ex

    c = Corpus(tmp_path, embedder=_embedder(), executor_factory=factory)
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    plans_before = len(executors[0].plans)
    files_before = _all_files(tmp_path)

    assert c.vector_index is not None
    monkeypatch.setattr(c.vector_index, "prepare", lambda *_args, **_kwargs: None)

    with pytest.raises(RuntimeError, match="vector preparation returned invalid payload"):
        c.add(Node(id="topic:dog", kind="topic", title="dog", body="canine"))

    assert len(executors[0].plans) == plans_before
    assert not (tmp_path / "topic" / "dog.md").exists()
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:dog") is None
    assert c.search("dog") == []
    assert [n.id for n in c.all()] == ["topic:cat"]


def test_rename_missing_prepared_vector_for_node_or_referrer_fails_before_execute(tmp_path, monkeypatch):
    executors: list[RecordingExecutor] = []

    def factory(root):
        ex = RecordingExecutor(root)
        executors.append(ex)
        return ex

    c = Corpus(tmp_path, embedder=_embedder(), executor_factory=factory)
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    c.add(
        Node(
            id="topic:dog",
            kind="topic",
            title="dog",
            body="canine",
            relations=[relates_to("topic:dog", "topic:cat")],
        )
    )
    assert c.vector_index is not None
    real_prepare = c.vector_index.prepare

    # Missing prepared vector for renamed node itself.
    plans_before = len(executors[0].plans)
    files_before = _all_files(tmp_path)
    monkeypatch.setattr(c.vector_index, "prepare", lambda *_args, **_kwargs: None)
    with pytest.raises(RuntimeError, match="vector preparation returned invalid payload"):
        c.rename("topic:cat", "topic:kitten")
    assert len(executors[0].plans) == plans_before
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:cat") is not None
    assert c.index.resolve_uid("topic:kitten") is None

    # Missing prepared vector for a referrer (renamed node succeeds).
    def drop_referrer(node, embedder, cache):
        if node.id == "topic:dog":
            return None
        return real_prepare(node, embedder, cache)

    monkeypatch.setattr(c.vector_index, "prepare", drop_referrer)
    with pytest.raises(RuntimeError, match="vector preparation returned invalid payload"):
        c.rename("topic:cat", "topic:kitten")
    assert len(executors[0].plans) == plans_before
    assert _all_files(tmp_path) == files_before
    assert c.index.resolve_uid("topic:cat") is not None
    assert c.index.resolve_uid("topic:kitten") is None
    assert c.get("topic:dog").relations[0].target == "topic:cat"


def test_rename_with_referrer_uses_id_only_refresh_without_reembedding(tmp_path):
    calls: list[list[str]] = []

    class CountingEmbedder(DictEmbedder):
        def embed(self, texts):
            calls.append(list(texts))
            return super().embed(texts)

    embedder = CountingEmbedder({"cat\n\nfeline": PET, "dog\n\ncanine": PET2})
    c = Corpus(tmp_path, embedder=embedder)
    c.add(Node(id="topic:cat", kind="topic", title="cat", body="feline"))
    c.add(
        Node(
            id="topic:dog",
            kind="topic",
            title="dog",
            body="canine",
            relations=[relates_to("topic:dog", "topic:cat")],
        )
    )
    calls_before = len(calls)

    c.rename("topic:cat", "topic:kitten")

    assert len(calls) == calls_before
    assert [h.id for h in c.similar("topic:dog")] == ["topic:kitten"]
    assert [h.id for h in c.query_vector(PET, k=1)] == ["topic:kitten"]
    assert c.get("topic:dog").relations[0].target == "topic:kitten"
