# src/session_recall/retrieve.py
import json
import math
import re
import time
from collections import deque
from . import config
from .chunking import DEFAULT_ROLES
from .store import Store
from .embed import Embedder
from .rerank import Reranker
from .models import Anchor, Turn
from .scope import repo_root, in_scope, project_label
from .snippets import human_ask, query_snippet
from .timefmt import humanize_ts
from .transcripts import (
    TranscriptEvent,
    is_navigable,
    iter_transcript_events,
    sanitize_raw,
)

def _snippet(text: str, n: int = 200) -> str:
    return text[:n] + ("…" if len(text) > n else "")


# A session is a unit of work: ten hits from one session read as one answer
# repeated. Past this many per session, other sessions get the slots first.
PER_SESSION = 2
# "Active" in recent_sessions: some turn landed within this window.
ACTIVE_WINDOW_S = 600
# A meta-docs record older than this is flagged stale: the generator that
# writes them runs on its own schedule and may have stopped, while the
# transcripts it distils keep moving.
STALE_DOC_S = 30 * 86400
# Recency prior. The reranker scores relevance only, so "the latest PR" is
# answered with the July PR when the October one phrases it less closely.
# When the query asks for what is current (or the caller says recent_first),
# each hit gets RECENCY_WEIGHT * exp(-age / RECENCY_TAU) on top of its score:
# today +0.20, a month ago +0.07, three months ago +0.01 — enough to break
# the near-ties that matter, never enough to lift an irrelevant hit.
RECENCY_WEIGHT = 0.2
RECENCY_TAU_S = 30 * 86400
# A long turn is many sub-chunks; left alone they could fill the whole
# candidate pool with one answer. Candidates are over-fetched by this factor
# and each turn keeps at most PIECES_PER_TURN of them before reranking.
CANDIDATE_FACTOR = 3
PIECES_PER_TURN = 3
# sqlite-vec 0.1.9 refuses k > 4096; fts5 has no such limit but a pool is a pool.
KNN_MAX = 4096
FTS_MAX = 4096
# Reciprocal-rank fusion constant for the no-reranker order (the usual 60).
# WHY: docs/decisions/2026-12-12-loud-degrade-rrf-lean-answers.md
RRF_K = 60
_TEMPORAL = re.compile(
    r"(?i)(?<!\w)(последн\w*|сейчас|текущ\w*|актуальн\w*|недавн\w*|свеж\w*|"
    r"сегодня|вчера|на этой неделе|latest|newest|current(?:ly)?|recent(?:ly)?|"
    r"now|today|yesterday|this week)(?!\w)")


def asks_for_current(query: str) -> bool:
    """Does the wording ask for the current state rather than any time?"""
    return bool(_TEMPORAL.search(query or ""))


def diversify(items: list, k: int, per_session: int, key) -> list:
    """Top-k in rank order with at most `per_session` items per session.

    Overflow is not thrown away: when there are fewer distinct sessions than
    slots, the remaining slots are back-filled in rank order, so a narrow
    history still returns k hits. per_session <= 0 disables the cap."""
    if per_session <= 0:
        return items[:k]
    picked: list[int] = []
    overflow: list[int] = []
    counts: dict = {}
    for i, item in enumerate(items):
        if len(picked) == k:
            break
        sid = key(item)
        if counts.get(sid, 0) < per_session:
            counts[sid] = counts.get(sid, 0) + 1
            picked.append(i)
        else:
            overflow.append(i)
    picked += overflow[:k - len(picked)]
    return [items[i] for i in sorted(picked)]


def _match_snippet(text: str, pattern: str, n: int = 240) -> str:
    """Return a bounded grep snippet centered near the actual match."""
    index = text.find(pattern)
    if index < 0:
        return _snippet(text, n)
    start = max(0, index - n // 3)
    end = min(len(text), start + n)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")

def _turn_key(c) -> tuple:
    """What counts as one turn when sub-chunks compete for a hit.

    A resumed Claude session copies its turns under a new sessionId with the
    same event uuids (249 such turns in the 2026-11-08 index). Hash dedup can
    keep piece A from one copy and piece B from the other, so a session-keyed
    collapse showed the same answer twice. Claude uuids are UUID4, unique
    across sessions, so there the turn is the uuid alone. Other sources keep
    the session in the key: Codex uuids embed it anyway, and Cursor bubble ids
    are only known to be unique within their composer."""
    if c.source == "claude":
        return (c.source, c.uuid)
    return (c.source, c.session_id, c.uuid)


class SearchResult(list):
    """Anchors plus how they were found. Subclasses list so every existing caller
    keeps indexing and iterating unchanged; `degraded` carries the health note that
    the tool boundary turns into a warning for the agent."""

    def __init__(self, anchors=(), degraded: str | None = None):
        super().__init__(anchors)
        self.degraded = degraded


def metadocs_configured() -> bool:
    """Is the meta-docs feature set up on this machine (metadocs.json present)?
    The switch for whether its records may rank: moving the config aside turns
    the feature off end to end, records already in the index included."""
    from .metadocs import config as md_config
    try:
        return md_config.load() is not None
    except Exception:
        return False


def _join_notes(*notes: "str | None") -> str | None:
    kept = [n for n in notes if n]
    return "; ".join(kept) if kept else None


class Recall:
    def __init__(self, store: Store, embedder: Embedder,
                 reranker: "Reranker | None" = None, metadocs: bool = True):
        self.store = store
        self.embedder = embedder
        self.reranker = reranker
        # False = meta-docs records never rank (see metadocs_configured).
        self.metadocs = metadocs
        # Raw-only grep anchors have no chunks row. Keep an in-process hint so
        # the normal grep -> expand/step flow resolves without rescanning the
        # corpus; a streaming fallback below covers process restarts.
        self._anchor_files: dict[tuple[str, str, str], str] = {}

    @staticmethod
    def _validate_source(source: str | None) -> None:
        if source not in {None, "claude", "codex", "cursor", "antigravity"}:
            raise ValueError(
                f"source must be 'claude', 'codex', 'cursor', 'antigravity', "
                f"or omitted; got {source!r}")

    @staticmethod
    def _anchor(c, score: "float | None", query: str = "",
                now: int | None = None) -> Anchor:
        now = int(time.time()) if now is None else now
        stale = (True if c.source == "metadocs" and c.ts and now - c.ts > STALE_DOC_S
                 else None)
        return Anchor(session_id=c.session_id, uuid=c.uuid, role=c.role,
                      snippet=query_snippet(c.text, query), score=score,
                      project=c.project, when=c.ts, source=c.source, stale=stale)

    def _with_repos(self, anchors: list[Anchor]) -> list[Anchor]:
        """Attach each hit's session attribution (labels, most-touched first)."""
        keys = {(a.source, a.session_id) for a in anchors
                if a.source in ("claude", "codex", "antigravity")}
        repos = self.store.session_repos(keys) if keys else {}
        for a in anchors:
            found = repos.get((a.source, a.session_id))
            if found is not None:
                a.repos = [r["repo"] for r in found]
        return anchors

    def _pool(self, fetch, want: int, chunk_by_id: dict, hard_max: int) -> list[int]:
        """Ordered candidate ids from `fetch(n)`, at most PIECES_PER_TURN per
        turn, at most 2*want in all. The pool is widened (x CANDIDATE_FACTOR,
        up to hard_max) while the cap leaves fewer than `want` candidates and
        the fetch was still full: one answer split into 350 pieces must not be
        the whole page. Chunks read along the way land in chunk_by_id."""
        n = min(want * CANDIDATE_FACTOR, hard_max)
        while True:
            ids = fetch(n)
            chunk_by_id.update(self.store.get_chunks(
                cid for cid in ids if cid not in chunk_by_id))
            pieces: dict[tuple, set[str]] = {}
            kept: list[int] = []
            for cid in ids:
                c = chunk_by_id.get(cid)
                if c is None:
                    continue  # deleted mid-search: costs its own slot, not the search
                if c.source == "metadocs" and not self.metadocs:
                    continue  # feature switched off: its old records stay out
                turn = _turn_key(c)
                seen = pieces.setdefault(turn, set())
                if c.content_hash in seen:
                    continue  # a resumed copy of a piece already in: not a new piece
                if len(seen) >= PIECES_PER_TURN:
                    continue
                seen.add(c.content_hash)
                kept.append(cid)
                if len(kept) >= 2 * want:
                    break
            if len(kept) >= want or len(ids) < n or n >= hard_max:
                return kept
            n = min(n * CANDIDATE_FACTOR, hard_max)

    def recall_search(self, query: str, k: int = 10, candidates: int = 100,
                      scope_cwd: str | None = None,
                      source: str | None = None,
                      start_ts: int | None = None,
                      end_ts: int | None = None,
                      project: str | None = None,
                      per_session: int = PER_SESSION,
                      include_summaries: bool = False,
                      recent_first: bool | None = None,
                      now: int | None = None) -> list[Anchor]:
        self._validate_source(source)
        # scope_cwd is the agent's raw cwd; normalize to a repo root so the main
        # checkout and every worktree under it collapse to one scope. None = global.
        root = repo_root(scope_cwd) if scope_cwd else None
        roles = DEFAULT_ROLES + (("summary",) if include_summaries else ())
        now = int(time.time()) if now is None else now
        recent = bool(recent_first) or (recent_first is None and asks_for_current(query))
        degraded: str | None = None
        knn_ids: list[int] = []
        dist: dict[int, float] = {}
        chunk_by_id: dict = {}
        stored_fp = self.store.get_meta("embed_fp")
        if stored_fp and stored_fp != config.embed_fingerprint():
            # A same-dim model swap passes the schema check but puts the query
            # in a different vector space than the corpus — matches would be
            # silent noise. Refuse the mix: words still work, `index` heals it.
            if stored_fp == "mixed":
                degraded = (
                    "mixed embedding spaces: at least one index source still "
                    "uses another model — semantic ranking is off until "
                    "`session-recall index` finishes cleanly for every source")
            else:
                degraded = (f"embedder changed: the index was built with {stored_fp}, "
                            f"the current config is {config.embed_fingerprint()} — "
                            "semantic ranking is off until `session-recall index` "
                            "re-embeds")
        else:
            try:
                qv = self.embedder.embed_query(query)

                def knn(n):
                    rows = self.store.knn(
                        qv, n, scope_root=root, source=source, start_ts=start_ts,
                        end_ts=end_ts, project=project, roles=roles)
                    dist.update(rows)
                    return [cid for cid, _ in rows]
                knn_ids = self._pool(knn, candidates, chunk_by_id, KNN_MAX)
            except Exception as exc:
                # WHY: docs/decisions/2026-07-26-voyage-403-egress-and-degraded-flag.md
                # Embedding unavailable -> FTS-only. Never hard-fail: keyword hits still
                # beat nothing. But say so — a silent fallback looks identical to a
                # healthy search that found little, and the caller stops trusting recall
                # instead of fixing the embedder.
                degraded = (f"fts-only: embeddings unavailable, semantic ranking is off — "
                            f"only literal word matches are returned ({type(exc).__name__}: {exc})")

        def fts(n):
            return self.store.fts(
                query, n, scope_root=root, source=source, start_ts=start_ts,
                end_ts=end_ts, project=project, roles=roles)
        # Keyword hits are the exact-identifier path (an error string, a
        # symbol): they get their own per-turn cap and are never trimmed away
        # by the semantic pool.
        fts_ids = self._pool(fts, candidates, chunk_by_id, FTS_MAX)
        # Union against what the KNN pool KEPT, not what it fetched: an id the
        # semantic cap threw away is still a valid keyword candidate.
        kept_knn = set(knn_ids)
        order = knn_ids + [cid for cid in fts_ids if cid not in kept_knn]
        if not order:
            return SearchResult([], degraded)
        # Collapse exact duplicates (same content across resumed sessions / sidechains) so
        # identical text never wastes two top-k slots. All rows stay in the DB (provenance);
        # we keep the highest-priority occurrence (KNN order, then FTS) — or, when the
        # caller wants what is current, the newest one.
        kept_by_hash: dict[str, int] = {}
        distinct: list[int] = []
        for cid in order:
            c = chunk_by_id[cid]
            kept = kept_by_hash.get(c.content_hash)
            if kept is not None:
                if recent and c.ts > chunk_by_id[kept].ts:
                    distinct[distinct.index(kept)] = cid
                    kept_by_hash[c.content_hash] = cid
                continue
            kept_by_hash[c.content_hash] = cid
            distinct.append(cid)

        # Rerank if a reranker is configured AND reachable. The reranker is OPTIONAL (some
        # embedding providers ship none) and may be down — either way we fall back to the
        # KNN/FTS candidate order so recall never hard-fails.
        # The reranker orders ALL candidates (it scores every document either
        # way): the per-session cap below needs the full order to back-fill.
        ranked: list[tuple[int, float]] | None = None
        if self.reranker is not None:
            try:
                ranked = self.reranker.rerank(
                    query, [chunk_by_id[cid].text for cid in distinct],
                    top_k=len(distinct))
            except Exception as exc:
                # Same rule as the embedder above: fall back, but say so. A
                # swallowed reranker failure looked exactly like a healthy
                # search with a worse order.
                ranked = None
                degraded = _join_notes(degraded, (
                    f"no-rerank: the reranker did not respond, results are in "
                    f"the cruder candidate order ({type(exc).__name__}: {exc})"))

        # Rank value the recency bonus rides on when there is no reranker
        # score; None = keep the plain candidate order.
        fused_rank: dict[int, float] | None = None
        if ranked is not None:
            scored = [(distinct[idx], score) for idx, score in ranked]
        else:
            if knn_ids and fts_ids:
                # No reranker: fuse the two lists by rank instead of appending
                # keyword hits after the whole semantic pool, where an exact
                # identifier (first by words, 200th by meaning) never reached
                # the page. Normalised so "first in both lists" is 1.0.
                by_hash: dict[str, float] = {}
                for ids in (knn_ids, fts_ids):
                    for rank, cid in enumerate(ids):
                        h = chunk_by_id[cid].content_hash
                        by_hash[h] = by_hash.get(h, 0.0) + 1.0 / (RRF_K + rank + 1)
                top = 2.0 / (RRF_K + 1)
                fused_rank = {cid: by_hash[chunk_by_id[cid].content_hash] / top
                              for cid in distinct}
                distinct.sort(key=lambda cid: fused_rank[cid], reverse=True)  # stable
            # score stays the KNN similarity, monotonic and metric-agnostic.
            # Keyword-only hits carry None (no distance), not a fake 0.0 that
            # reads as "irrelevant" at the tool boundary.
            scored = []
            for cid in distinct:
                d = dist.get(cid)
                scored.append((cid, round(1.0 / (1.0 + d), 4)
                               if isinstance(d, (int, float)) else None))
        # A long turn is several sub-chunks; they compete as one hit, the
        # best-ranked piece standing for the turn (see _turn_key for why a
        # resumed copy of the turn is the same turn).
        seen_turns: set[tuple] = set()
        per_turn: list[tuple[int, float | None]] = []
        for cid, score in scored:
            c = chunk_by_id[cid]
            key = _turn_key(c)
            if key in seen_turns:
                continue
            seen_turns.add(key)
            per_turn.append((cid, score))
        scored = per_turn
        if recent:
            # The bonus rides on a relevance score. Keyword-only hits have
            # none (score None), so they keep their bm25 order after the
            # scored ones: recency must break near-ties, never replace
            # relevance — in a degraded, FTS-only search nothing moves.
            def fused(item):
                cid, score = item
                ts = chunk_by_id[cid].ts
                bonus = (RECENCY_WEIGHT * math.exp(-max(0, now - ts) / RECENCY_TAU_S)
                         if ts else 0.0)
                base = fused_rank[cid] if fused_rank is not None else score
                return base + bonus
            if fused_rank is not None:
                # Fused order: every hit has a rank value, keyword-only too.
                scored.sort(key=fused, reverse=True)
            else:
                with_score = [item for item in scored if item[1] is not None]
                with_score.sort(key=fused, reverse=True)  # stable: ties keep rank order
                scored = with_score + [item for item in scored if item[1] is None]
        picked = diversify(scored, k, per_session,
                           key=lambda item: (chunk_by_id[item[0]].source,
                                             chunk_by_id[item[0]].session_id))
        return SearchResult(
            self._with_repos([self._anchor(chunk_by_id[cid], score, query, now)
                              for cid, score in picked]),
            degraded)

    def _files_for(self, uuid: str, session_id: str | None,
                   source: str | None = None) -> list[str]:
        """Transcript path candidates for an anchor. A uuid straight from
        recall_search resolves via chunks; grep anchors may point at raw turns
        that never became chunks (tool_result-only turns, filtered boilerplate),
        so fall back to the anchor's session: its chunk-bearing files, else the
        <session_id>.jsonl or /brain/<session_id>/ transcript itself."""
        self._validate_source(source)
        files: list[str] = []
        exact_files: set[str] = set()
        for hinted_source in (
                (source,) if source else ("claude", "codex", "cursor", "antigravity")):
            hinted = self._anchor_files.get((hinted_source, session_id or "", uuid))
            if hinted and hinted not in files:
                files.append(hinted)
                exact_files.add(hinted)

        source_sql = " AND source = ?" if source else ""
        uuid_params = (uuid, source) if source else (uuid,)
        uuid_files = [r[0] for r in self.store.db.execute(
            f"SELECT DISTINCT file_path FROM chunks WHERE uuid = ?{source_sql}",
            uuid_params).fetchall()]
        exact_files.update(uuid_files)
        files += [path for path in uuid_files if path not in files]
        if session_id:
            sid_params = (session_id, source) if source else (session_id,)
            files += [r[0] for r in self.store.db.execute(
                f"SELECT DISTINCT file_path FROM chunks WHERE session_id = ?{source_sql}",
                sid_params).fetchall() if r[0] not in files]
            escaped = (session_id.replace("\\", "\\\\")
                       .replace("_", "\\_").replace("%", "\\%"))
            indexed_source_sql = " AND source = ?" if source else ""
            like_file = "%" + escaped + ".jsonl"
            like_dir = "%/" + escaped + "/%"
            indexed_params = ((like_file, like_dir, source)
                              if source else (like_file, like_dir))
            files += [r[0] for r in self.store.db.execute(
                f"SELECT path FROM indexed_files WHERE "
                f"(path LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\')"
                f"{indexed_source_sql}", indexed_params).fetchall() if r[0] not in files]
        if files and not exact_files:
            # A resumed/mixed Claude transcript can carry a raw-only secondary
            # session while another file owns that session's surface chunks.
            # Try the cheap session/filename guesses first, then let _window
            # stream the remaining indexed files until the exact pair is found.
            indexed_source_sql = " WHERE source = ?" if source else ""
            indexed_params = (source,) if source else ()
            files += [row[0] for row in self.store.db.execute(
                f"SELECT path FROM indexed_files{indexed_source_sql}",
                indexed_params,
            ).fetchall() if row[0] not in files]
        if not files and session_id:
            # Compatibility fallback for a raw-only secondary Claude session
            # inside a mixed transcript whose filename belongs to another
            # session. Stream until the exact opaque uuid is found.
            indexed_source_sql = " WHERE source = ?" if source else ""
            indexed_params = (source,) if source else ()
            for path, path_source in self.store.db.execute(
                    f"SELECT path, source FROM indexed_files{indexed_source_sql}",
                    indexed_params).fetchall():
                try:
                    for event in iter_transcript_events(path, source=path_source):
                        if event.uuid == uuid and event.session_id == session_id:
                            files.append(path)
                            self._anchor_files[(path_source, session_id, uuid)] = path
                            break
                except OSError:
                    continue
                if files:
                    break
        if not files:
            raise LookupError(
                f"no indexed transcript for uuid={uuid!r} session_id={session_id!r} "
                f"(is the index fresh? run `session-recall index`)")
        return files

    @staticmethod
    def _as_turn(event: TranscriptEvent) -> Turn:
        """Render one normalized event without raw envelopes or encrypted fields."""
        return Turn(
            role=event.role,
            type=event.type,
            content=event.content,
            raw={"uuid": event.uuid, "timestamp": event.timestamp},
            source=event.source,
        )

    def _window(self, session_id: str, uuid: str, before: int, after: int,
                source: str | None) -> list[Turn] | None:
        """Stream to an anchor and retain only its bounded navigation window."""
        for path in self._files_for(uuid, session_id, source=source):
            path_source = source or self.store.indexed_source(path)
            previous: deque[Turn] = deque(maxlen=max(0, before))
            out: list[Turn] = []
            found = False
            remaining = max(0, after)
            try:
                for event in iter_transcript_events(path, source=path_source):
                    if not found:
                        if event.uuid == uuid and (
                                not session_id or event.session_id == session_id):
                            out = list(previous)
                            out.append(self._as_turn(event))
                            found = True
                            if remaining == 0:
                                return out
                        elif is_navigable(event):
                            previous.append(self._as_turn(event))
                        continue

                    if is_navigable(event):
                        out.append(self._as_turn(event))
                        remaining -= 1
                        if remaining == 0:
                            return out
            except OSError:
                # A transcript may be archived/deleted after indexing. Try any
                # other candidate and degrade to [] instead of crashing recall.
                continue
            if found:
                return out
        return None

    def expand_around(self, session_id: str, uuid: str, before: int = 2, after: int = 2,
                      source: str | None = None) -> list[Turn]:
        window = self._window(session_id, uuid, before, after, source)
        return window or []

    def step(self, session_id: str, uuid: str, direction: str, count: int = 1,
             source: str | None = None) -> list[Turn]:
        if count < 0:
            raise ValueError(f"count must be non-negative, got {count!r}")
        if direction == "next":
            window = self._window(session_id, uuid, 0, count, source)
            if window and len(window) == count + 1:
                return [window[-1]]
        elif direction == "prev":
            window = self._window(session_id, uuid, count, 0, source)
            if window and len(window) == count + 1:
                return [window[0]]
        else:
            raise ValueError(f"direction must be 'next' or 'prev', got {direction!r}")
        return []

    def keyword(self, pattern: str, k: int = 10, scope_cwd: str | None = None,
                source: str | None = None,
                project: str | None = None) -> list[Anchor]:
        """Exact-identifier lookup through the full-text index.

        `grep` streams every raw transcript and is the only way to reach
        content that never became a chunk, but on a hub that is ~50 s for a
        string that occurs nowhere — exactly the case an agent hits while
        probing identifiers. This answers from fts_chunks in milliseconds:
        turns whose text contains `pattern` verbatim (case-insensitive) come
        first with score 1.0, then the closest keyword matches with None.
        """
        self._validate_source(source)
        if k < 1 or not pattern.strip():
            return []
        root = repo_root(scope_cwd) if scope_cwd else None
        ids = self.store.fts(pattern, max(k * 5, 50), scope_root=root,
                             source=source, project=project, roles=DEFAULT_ROLES)
        chunks = self.store.get_chunks(ids)
        needle = pattern.lower()
        exact, near, seen = [], [], set()
        for cid in ids:
            c = chunks.get(cid)
            if c is None or (c.source == "metadocs" and not self.metadocs):
                continue
            key = _turn_key(c)
            if key in seen:
                continue
            seen.add(key)
            (exact if needle in c.text.lower() else near).append(c)
        now = int(time.time())
        anchors = [self._anchor(c, 1.0, pattern, now) for c in exact[:k]]
        anchors += [self._anchor(c, None, pattern, now) for c in near[:k - len(anchors)]]
        return self._with_repos(anchors)

    def grep(self, pattern: str, session_id: str | None = None,
             scope_cwd: str | None = None,
             source: str | None = None, limit: int = 20,
             start_ts: int | None = None,
             end_ts: int | None = None,
             project: str | None = None) -> list[Anchor]:
        self._validate_source(source)
        if limit < 1:
            return []
        root = repo_root(scope_cwd) if scope_cwd else None
        # Sessions that worked on the scoped repo / named project from
        # elsewhere: they pass the filter whatever their cwd says.
        touched_root = self.store.sessions_touching(root=root) if root else set()
        touched_project = (self.store.sessions_touching(repo=project)
                           if project else set())
        # Per-path chunk metadata. A file can carry SEVERAL (sid, cwd) pairs —
        # resumed sessions mix sessionIds in one transcript — so this is only a
        # fast-path skip (skip a file when NO row could match) and a fallback for
        # turns lacking their own fields; the authoritative filter is per turn.
        meta: dict[str, list[tuple[str, str, str, str]]] = {}
        for sid, path, chunk_project, cwd, chunk_source in self.store.db.execute(
                "SELECT DISTINCT session_id, file_path, project, cwd, source FROM chunks"
                ).fetchall():
            meta.setdefault(path, []).append((sid, chunk_project, cwd, chunk_source))
        # Scan ALL indexed transcripts, not just chunk-bearing ones: a file whose
        # every turn was filtered at extract (harness boilerplate, tool-only) is
        # exactly the under-the-hood content grep exists for.
        indexed = self.store.db.execute(
            "SELECT path, source FROM indexed_files").fetchall()
        paths = [(p, s or "claude") for p, s in indexed if not source or s == source]
        known = {p for p, _ in paths}
        paths += [(p, rows[0][3]) for p, rows in meta.items()
                  if p not in known and (not source or rows[0][3] == source)]
        hits: list[Anchor] = []
        for path, path_source in paths:
            rows = meta.get(path)
            if rows:
                # Codex and Antigravity files have one stable session id. Claude
                # resumed/mixed files may contain raw-only secondary sessions
                # absent from chunks, so their authoritative filter stays per-event.
                if (path_source in ("codex", "antigravity") and session_id
                        and not any(s == session_id for s, _, _, _ in rows)):
                    continue
            try:
                # Strictly streaming: the largest local Codex rollout can be
                # hundreds of MB, and grep touches every indexed transcript.
                for event in iter_transcript_events(path, source=path_source):
                    if start_ts is not None or end_ts is not None:
                        if not event.ts:
                            continue
                        if start_ts is not None and event.ts < start_ts:
                            continue
                        if end_ts is not None and event.ts >= end_ts:
                            continue
                    t_sid = event.session_id or (rows[0][0] if rows else "")
                    if session_id and t_sid != session_id:
                        continue
                    t_cwd = event.cwd or (rows[0][2] if rows else "")
                    t_key = (event.source, t_sid)
                    if root and t_key not in touched_root:
                        if t_cwd:
                            if not in_scope(t_cwd, root):
                                continue
                        else:
                            continue  # no cwd evidence -> not provably in scope
                    label = None
                    if project and t_key not in touched_project:
                        label = self._grep_label(t_cwd, rows)
                        if label.lower() != project.lower():
                            continue
                    blob = json.dumps(sanitize_raw(event.obj), ensure_ascii=False)
                    if pattern in blob:
                        if label is None:
                            label = self._grep_label(t_cwd, rows)
                        self._anchor_files[(event.source, t_sid, event.uuid)] = path
                        hits.append(Anchor(
                            session_id=t_sid,
                            uuid=event.uuid,
                            role=event.role or event.type,
                            snippet=_match_snippet(blob, pattern),
                            score=1.0,
                            project=label,
                            when=event.ts,
                            source=event.source,
                        ))
                        if len(hits) >= limit:
                            return self._with_repos(hits)
            except OSError:
                continue
        return self._with_repos(hits)

    @staticmethod
    def _grep_label(cwd: str, rows) -> str:
        return project_label(cwd) if cwd else (rows[0][1] if rows else "")

    def recent_sessions(self, scope_cwd: str | None = None, limit: int = 10,
                        now: int | None = None,
                        source: str | None = None,
                        start_ts: int | None = None,
                        end_ts: int | None = None,
                        project: str | None = None) -> list[dict]:
        self._validate_source(source)
        # Freshest sessions first — answers "what's the current state / how fresh is
        # the index" (the top entry's last_activity IS the effective freshness) and
        # surfaces the sessions of a thread spread across resume-created session_ids,
        # so the arc can be reassembled without manual sorting. now is injectable for
        # deterministic tests. WHY: docs/decisions/2026-06-27-recall-ergonomics-when-and-recent-sessions.md
        root = repo_root(scope_cwd) if scope_cwd else None
        now = int(time.time()) if now is None else now
        out: list[dict] = []
        rows = self.store.recent_sessions(
            root, limit, source=source, start_ts=start_ts, end_ts=end_ts,
            project=project)
        repos = self.store.session_repos(
            (s, sid) for s, sid, *_ in rows if s in ("claude", "codex", "antigravity"))
        for row_source, sid, label, last_ts, turns in rows:
            # Who is doing what, at a glance: the first real ask (not the
            # side-session envelope or a desktop event), the latest ask and
            # the latest answer, where it runs and what it actually touches.
            first_ask = self._ask(sid, row_source, newest=False)
            out.append({
                "session_id": sid,
                "source": row_source,
                "project": label,
                "repos": repos.get((row_source, sid), []),
                "git_branch": self.store.latest_branch(sid, row_source),
                "started_by": self.store.started_by(row_source, sid),
                "turns": turns,
                "last_activity": last_ts,
                "last_activity_human": humanize_ts(last_ts, now),
                "active": bool(last_ts) and now - last_ts <= ACTIVE_WINDOW_S,
                "label": _snippet(first_ask or self.store.first_user_text(
                    sid, row_source), 120),
                "last_user": _snippet(self._ask(sid, row_source, newest=True) or "", 200),
                "last_assistant": _snippet(next(iter(self.store.session_texts(
                    sid, row_source, "assistant", newest=True, limit=1)), ""), 200),
            })
        return out

    def _ask(self, session_id: str, source: str, newest: bool) -> str | None:
        """The first (or latest) turn in which someone actually asked something."""
        for text in self.store.session_texts(session_id, source, "user",
                                             newest=newest, limit=25):
            ask = human_ask(text)
            if ask:
                return ask
        return None
