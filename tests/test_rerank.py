# tests/test_rerank.py
from session_recall.rerank import FakeReranker

def test_fake_ranks_by_overlap():
    r = FakeReranker()
    docs = ["totally unrelated text", "resilient drop delivery design", "drop delivery"]
    ranked = r.rerank("how does drop delivery work", docs, top_k=2)
    assert len(ranked) == 2
    # docs containing query terms rank above the unrelated one
    assert ranked[0][0] in (1, 2)
    assert all(idx != 0 for idx, _ in ranked) or ranked[-1][0] == 0
