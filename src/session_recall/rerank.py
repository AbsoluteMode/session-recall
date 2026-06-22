# src/session_recall/rerank.py
from typing import Protocol
from .config import RERANK_MODEL

class Reranker(Protocol):
    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]: ...

class FakeReranker:
    """Deterministic lexical-overlap scorer. No network."""
    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        q = set(query.lower().split())
        scored = []
        for i, d in enumerate(documents):
            words = d.lower().split()
            overlap = sum(1 for w in words if w in q)
            score = overlap / (len(words) or 1)
            scored.append((i, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

class VoyageReranker:
    def __init__(self, model: str = RERANK_MODEL):
        import voyageai
        self.client = voyageai.Client()
        self.model = model

    def rerank(self, query: str, documents: list[str], top_k: int) -> list[tuple[int, float]]:
        if not documents:
            return []
        res = self.client.rerank(query, documents, model=self.model, top_k=top_k)
        results = [(r.index, r.relevance_score) for r in res.results]
        results.sort(key=lambda x: x[1], reverse=True)
        return results
