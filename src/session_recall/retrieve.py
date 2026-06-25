# src/session_recall/retrieve.py
import json
from pathlib import Path
from .store import Store
from .embed import Embedder
from .rerank import Reranker
from .models import Anchor, Turn

def _snippet(text: str, n: int = 200) -> str:
    return text[:n] + ("…" if len(text) > n else "")

class Recall:
    def __init__(self, store: Store, embedder: Embedder, reranker: Reranker):
        self.store = store
        self.embedder = embedder
        self.reranker = reranker

    def recall_search(self, query: str, k: int = 10, candidates: int = 100) -> list[Anchor]:
        ids: list[int] = []
        try:
            qv = self.embedder.embed_query(query)
            ids = [cid for cid, _ in self.store.knn(qv, candidates)]
        except Exception:
            pass  # degrade to FTS-only if embedding fails
        for cid in self.store.fts(query, candidates):
            if cid not in ids:
                ids.append(cid)
        if not ids:
            return []
        chunks = [self.store.get_chunk(cid) for cid in ids]
        # Collapse exact duplicates (same content across resumed sessions / sidechains)
        # BEFORE rerank, so identical text never wastes two top-k slots. All rows remain
        # in the DB (provenance preserved); we return one representative per content_hash,
        # keeping the highest-priority occurrence (KNN order, then FTS).
        seen: set[str] = set()
        distinct = []
        for c in chunks:
            if c.content_hash in seen:
                continue
            seen.add(c.content_hash)
            distinct.append(c)
        chunks = distinct
        ranked = self.reranker.rerank(query, [c.text for c in chunks], top_k=k)
        out = []
        for orig_idx, score in ranked:
            c = chunks[orig_idx]
            out.append(Anchor(session_id=c.session_id, uuid=c.uuid, role=c.role,
                              snippet=_snippet(c.text), score=score, project=c.project, when=c.ts))
        return out

    def _read_turns(self, file_path: str) -> list[dict]:
        turns = []
        with open(file_path, "rb") as f:
            for raw in f:
                try:
                    turns.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
        return turns

    def _file_for(self, uuid: str) -> str:
        row = self.store.db.execute(
            "SELECT file_path FROM chunks WHERE uuid = ? LIMIT 1", (uuid,)).fetchone()
        if not row:
            raise KeyError(uuid)
        return row[0]

    def _as_turn(self, obj: dict) -> Turn:
        msg = obj.get("message") or {}
        content = msg.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        return Turn(role=msg.get("role", ""), type=obj.get("type", ""), content=text or "", raw=obj)

    def expand_around(self, session_id: str, uuid: str, before: int = 2, after: int = 2) -> list[Turn]:
        objs = self._read_turns(self._file_for(uuid))
        idx = next((i for i, o in enumerate(objs) if o.get("uuid") == uuid), None)
        if idx is None:
            return []
        lo, hi = max(0, idx - before), min(len(objs), idx + after + 1)
        return [self._as_turn(o) for o in objs[lo:hi]]

    def step(self, session_id: str, uuid: str, direction: str, count: int = 1) -> list[Turn]:
        objs = self._read_turns(self._file_for(uuid))
        idx = next((i for i, o in enumerate(objs) if o.get("uuid") == uuid), None)
        if idx is None:
            return []
        if direction == "next":
            target = idx + count
        elif direction == "prev":
            target = idx - count
        else:
            raise ValueError(f"direction must be 'next' or 'prev', got {direction!r}")
        if 0 <= target < len(objs):
            return [self._as_turn(objs[target])]
        return []

    def grep(self, pattern: str, session_id: str | None = None) -> list[Anchor]:
        rows = self.store.db.execute(
            "SELECT DISTINCT session_id, file_path, project FROM chunks"
            + (" WHERE session_id = ?" if session_id else ""),
            (session_id,) if session_id else ()).fetchall()
        hits: list[Anchor] = []
        for sid, path, project in rows:
            for o in self._read_turns(path):
                blob = json.dumps(o, ensure_ascii=False)
                if pattern in blob:
                    hits.append(Anchor(session_id=sid, uuid=o.get("uuid", ""), role=o.get("type", ""),
                                       snippet=_snippet(blob), score=1.0, project=project,
                                       when=0))
        return hits
