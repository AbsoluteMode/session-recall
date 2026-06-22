import hashlib
import math
from typing import Protocol
from .config import EMBED_MODEL, EMBED_DIM

class Embedder(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...

class FakeEmbedder:
    """Deterministic pseudo-embeddings from text hash. No network."""
    def __init__(self, dim: int = EMBED_DIM):
        self.dim = dim
        self.doc_calls = 0

    def _vec(self, text: str) -> list[float]:
        h = hashlib.sha256(text.encode("utf-8")).digest()
        seed = int.from_bytes(h[:8], "big")
        vals = []
        for _ in range(self.dim):
            seed = (seed * 6364136223846793005 + 1442695040888963407) & ((1 << 64) - 1)
            vals.append((seed >> 11) / float(1 << 53) * 2 - 1)
        norm = math.sqrt(sum(v * v for v in vals)) or 1.0
        return [v / norm for v in vals]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.doc_calls += 1
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)

class VoyageEmbedder:
    """Real Voyage embedder. Reads VOYAGE_API_KEY from env."""
    def __init__(self, model: str = EMBED_MODEL):
        import voyageai
        self.client = voyageai.Client()
        self.model = model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 128):
            batch = texts[i:i + 128]
            out.extend(self.client.embed(batch, model=self.model, input_type="document").embeddings)
        return out

    def embed_query(self, text: str) -> list[float]:
        return self.client.embed([text], model=self.model, input_type="query").embeddings[0]
