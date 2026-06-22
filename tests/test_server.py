# tests/test_server.py
import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.rerank import FakeReranker
from session_recall.index import index_corpus
from session_recall.retrieve import Recall
import session_recall.server as server

def test_tool_functions_delegate(tmp_path, monkeypatch):
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    store = Store(tmp_path / "s.db")
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    monkeypatch.setattr(server, "_recall", Recall(store, FakeEmbedder(), FakeReranker()))
    out = server.recall_search("cache embeddings", k=1)
    assert out and "cache" in out[0]["snippet"]
