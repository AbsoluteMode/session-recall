import shutil
from pathlib import Path
from session_recall.store import Store
from session_recall.embed import FakeEmbedder
from session_recall.index import index_corpus

def _corpus(tmp_path) -> Path:
    proj = tmp_path / "projects" / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")
    return tmp_path / "projects"

def test_index_then_incremental_noop(tmp_path):
    projects = _corpus(tmp_path)
    store = Store(tmp_path / "i.db")
    emb = FakeEmbedder()
    first = index_corpus(store, emb, projects)
    assert first == 2  # 2 surface chunks in fixture
    calls_after_first = emb.doc_calls
    second = index_corpus(store, emb, projects)
    assert second == 0  # nothing changed -> no re-embed
    assert emb.doc_calls == calls_after_first  # embedder NOT re-invoked
    store.close()

def test_changed_file_reindexes(tmp_path):
    projects = _corpus(tmp_path)
    store = Store(tmp_path / "i.db")
    emb = FakeEmbedder()
    index_corpus(store, emb, projects)
    f = projects / "-Users-me-proj" / "session_a.jsonl"
    with open(f, "a") as fh:
        fh.write('{"type":"user","uuid":"u9","sessionId":"sa","message":{"role":"user","content":"new line"}}\n')
    added = index_corpus(store, emb, projects)
    assert added == 3  # whole file re-extracted after change (3 surface chunks now)
    store.close()
