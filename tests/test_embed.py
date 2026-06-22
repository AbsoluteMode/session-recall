from session_recall.embed import FakeEmbedder
from session_recall.config import EMBED_DIM

def test_fake_is_deterministic_and_right_dim():
    e = FakeEmbedder()
    v1 = e.embed_query("hello")
    v2 = e.embed_query("hello")
    assert v1 == v2 and len(v1) == EMBED_DIM
    assert e.embed_query("world") != v1

def test_fake_documents_batch():
    e = FakeEmbedder()
    vecs = e.embed_documents(["a", "b"])
    assert len(vecs) == 2 and all(len(v) == EMBED_DIM for v in vecs)
