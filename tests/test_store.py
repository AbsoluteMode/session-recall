from session_recall.store import Store
from session_recall.models import Chunk

def _chunk(uuid, text):
    return Chunk(session_id="s", uuid=uuid, role="user", text=text, project="p",
                 cwd="/c", git_branch="b", ts=1, file_path="/f.jsonl",
                 byte_offset=0, byte_len=5, turn_index=0, content_hash=uuid)

def test_add_and_knn(tmp_path):
    s = Store(tmp_path / "t.db")
    a = s.add(_chunk("u1", "alpha"), [1.0] + [0.0] * 1023)
    b = s.add(_chunk("u2", "beta"), [0.0, 1.0] + [0.0] * 1022)
    hits = s.knn([1.0] + [0.0] * 1023, n=2)
    assert hits[0][0] == a  # nearest is u1
    assert hits[1][0] == b
    assert isinstance(hits[0][1], float)
    assert hits[0][1] < hits[1][1]
    s.close()

def test_fts_and_get_chunk(tmp_path):
    s = Store(tmp_path / "t.db")
    cid = s.add(_chunk("u1", "embedding cache strategy"), [0.0] * 1024)
    assert s.fts("embedding", n=5) == [cid]
    assert s.get_chunk(cid).uuid == "u1"
    s.close()

def test_indexed_marker(tmp_path):
    s = Store(tmp_path / "t.db")
    assert not s.is_indexed("/f.jsonl", "sig1")
    s.mark_indexed("/f.jsonl", "sig1")
    assert s.is_indexed("/f.jsonl", "sig1")
    assert not s.is_indexed("/f.jsonl", "sig2")  # changed signature
    s.close()

def test_fts_or_join_non_adjacent_terms(tmp_path):
    """Regression for I2: fts("drop design", …) must match a chunk that contains
    both words but NOT as a consecutive phrase.  Under the old phrase-match
    implementation ("drop design") this would return nothing."""
    s = Store(tmp_path / "t.db")
    cid = s.add(_chunk("u1", "resilient drop delivery design"), [0.0] * 1024)
    hits = s.fts("drop design", 5)
    assert cid in hits, "OR-join FTS failed to match non-adjacent terms"
    s.close()

def test_fts_empty_query_returns_empty(tmp_path):
    """Empty query must short-circuit to [] without hitting SQLite."""
    s = Store(tmp_path / "t.db")
    s.add(_chunk("u1", "some text"), [0.0] * 1024)
    assert s.fts("", 5) == []
    s.close()
