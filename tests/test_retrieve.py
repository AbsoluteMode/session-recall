# tests/test_retrieve.py
import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.rerank import FakeReranker
from session_recall.index import index_corpus
from session_recall.retrieve import Recall

def _built(tmp_path):
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    store = Store(tmp_path / "r.db")
    emb = FakeEmbedder()
    index_corpus(store, emb, tmp_path / "projects")
    return Recall(store, emb, FakeReranker())

def test_recall_search_finds_relevant(tmp_path):
    r = _built(tmp_path)
    hits = r.recall_search("cache embeddings", k=2)
    assert hits
    assert "cache" in hits[0].snippet.lower()
    assert hits[0].session_id == "sa"

def test_expand_around_returns_raw_turn(tmp_path):
    r = _built(tmp_path)
    hits = r.recall_search("cache embeddings", k=1)
    turns = r.expand_around(hits[0].session_id, hits[0].uuid, before=1, after=1)
    # the assistant turn under the hood includes the thinking block excluded from the index
    assert any("secret reasoning" in t.content or t.type == "thinking" for t in turns)

def test_grep_scans_raw(tmp_path):
    r = _built(tmp_path)
    hits = r.grep("tool output not human")  # only existed under the hood
    assert hits and hits[0].session_id == "sa"

def test_expand_around_multifile_session_resolves_by_uuid(tmp_path):
    """Regression for I1: _file_for must look up by uuid, not session_id.

    session_a.jsonl and session_sidechain.jsonl both carry sessionId="sa".
    Before the fix, _file_for("sa") would return whichever file was found
    first in the DB — meaning side1 (which only exists in sidechain.jsonl)
    could not be expanded because the wrong file was opened.
    """
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    shutil.copy("tests/fixtures/session_sidechain.jsonl", proj / "session_sidechain.jsonl")
    store = Store(tmp_path / "r.db")
    emb = FakeEmbedder()
    index_corpus(store, emb, tmp_path / "projects")
    r = Recall(store, emb, FakeReranker())

    turns = r.expand_around("sa", "side1")
    assert turns, "expand_around returned nothing — uuid lookup broken"
    assert any("sidechain" in t.content for t in turns)
