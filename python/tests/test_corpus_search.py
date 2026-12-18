from __future__ import annotations

from nodes.core.corpus import Corpus
from nodes.core.node import Node
from nodes.core.relations import relates_to


def _seed(c: Corpus) -> None:
    c.add(Node(id="topic:a", kind="topic", title="alpha", body="alpha beta"))
    c.add(Node(id="topic:b", kind="topic", title="beta", body="gamma"))


def test_search_ranks_title_above_body_after_add(tmp_path):
    c = Corpus(tmp_path)
    _seed(c)
    assert [h.id for h in c.search("beta")] == ["topic:b", "topic:a"]


def test_search_reflects_delete(tmp_path):
    c = Corpus(tmp_path)
    _seed(c)
    c.delete("topic:b")
    assert [h.id for h in c.search("beta")] == ["topic:a"]  # only the body match remains


def test_search_reflects_rename(tmp_path):
    c = Corpus(tmp_path)
    _seed(c)
    c.rename("topic:a", "topic:a2")
    hits = c.search("alpha")
    assert [h.id for h in hits] == ["topic:a2"]  # hit carries the new id


def test_search_index_rebuilds_from_disk(tmp_path):
    c = Corpus(tmp_path)
    _seed(c)
    fresh = Corpus(tmp_path)  # second corpus scans the same dir
    assert [h.id for h in fresh.search("beta")] == [h.id for h in c.search("beta")]


def test_limit_is_honored_through_corpus(tmp_path):
    c = Corpus(tmp_path)
    _seed(c)
    assert len(c.search("beta", limit=1)) == 1


def test_rename_refreshes_edited_text_without_scanning_vocabulary(tmp_path):
    class KeyedPostings(dict):
        def __iter__(self):
            raise AssertionError("rename scanned the vocabulary")

        items = keys = values = __iter__

    c = Corpus(tmp_path)
    _seed(c)
    c.add(Node(
        id="topic:r", kind="topic", title="stale", body="stale beta",
        relations=[relates_to("topic:r", "topic:a")],
    ))
    c.add(Node(id="topic:e", kind="topic", title="the", relations=[relates_to("topic:e", "topic:a")]))
    c.flush_index()
    c = Corpus(tmp_path)
    edited = c.get("topic:r")
    edited.title = "newer"
    edited.body = "gamma"
    c.store.write_file(edited)
    c.search_index.postings = KeyedPostings(c.search_index.postings)

    c.rename("topic:a", "topic:z")
    assert c.search("stale") == []
    assert [h.id for h in c.search("newer")] == ["topic:r"]
    assert [h.id for h in c.search("alpha")] == ["topic:z"]
    c.delete("topic:r")
    assert c.search("newer") == []
    assert [h.id for h in c.search("gamma")] == ["topic:b"]
