# WHY: pysqlite3 used instead of stdlib sqlite3 because the macOS system Python 3.13
# sqlite3 is compiled without SQLITE_ENABLE_LOAD_EXTENSION, so enable_load_extension()
# and load_extension() are absent. pysqlite3 (wheel) provides them, which sqlite-vec
# requires to load vec0. The rest of the API (execute, fetchall, etc.) is identical.
import os
import re
import sqlite3
if not hasattr(sqlite3.Connection, "enable_load_extension"):
    import pysqlite3 as sqlite3  # type: ignore[no-redef]  # macOS stdlib lacks extension loading
from pathlib import Path
import sqlite_vec
from .config import EMBED_DIM
from .models import Chunk
from .snippets import stem
from .repos import owning_repo
from .scope import scope_clause

_COLS = ["session_id", "uuid", "role", "text", "project", "cwd",
         "git_branch", "ts", "file_path", "byte_offset", "byte_len",
         "turn_index", "content_hash", "source"]
_INT_COLS = {"ts", "byte_offset", "byte_len", "turn_index"}
_EDGE_PUNCT = "\"'`«»“”‘’()[]{}<>.,;:!?…"
_REQUIRED_READ_TABLES = (
    "chunks", "vec_chunks", "fts_chunks", "indexed_files",
    "meta", "session_repos", "session_info",
)
DEFAULT_READ_BUSY_TIMEOUT_MS = 10_000
DEFAULT_WRITE_BUSY_TIMEOUT_MS = 30_000


class SchemaOutdatedError(RuntimeError):
    """The index exists on disk, but is empty or missing tables/columns from a
    newer version. A read-only handle cannot migrate it — the user must run
    `session-recall index`."""


class IndexBusyError(RuntimeError):
    """Another writer held the database lock longer than `busy_timeout`."""


# Active driver's OperationalError: on macOS `pysqlite3` replaces stdlib
# `sqlite3`, and `pysqlite3.OperationalError` is not a subclass of stdlib's.
DBOperationalError = sqlite3.OperationalError


def fts_match(query: str) -> str:
    """FTS5 MATCH expression for a natural-language query.

    Punctuation around a word is stripped and a word without a letter or
    digit is dropped (the tokenizer would never match it). Words shorter
    than three characters are dropped unless they carry a digit (an
    "и"/"на"/"the" matches every row and only costs rank time); if nothing
    survives, every word is kept. Each word is cut to a crude stem and
    matched as a prefix, so "Гармонии" finds "Гармония" and "indexing"
    finds "indexed" — fts5's unicode61 tokenizer has no stemmer for either
    language."""
    words = [w for w in (t.strip(_EDGE_PUNCT) for t in query.split())
             if any(ch.isalnum() for ch in w)]
    terms = [t for t in words
             if len(t) >= 3 or any(ch.isdigit() for ch in t)] or words
    return " OR ".join(
        '"' + stem(t).replace('"', '""') + '"*' for t in terms)


class Store:
    def __init__(self, db_path: Path, read_only: bool = False, shared: bool = False,
                 busy_timeout_ms: int | None = None):
        """`read_only` opens the index for search only.

        A hub runs two processes against one database: the HTTP service reads,
        a timer indexes. sqlite-vec keeps its vectors in shadow tables, and a
        long-lived read-write connection from the service made the indexer's
        writes fail with "could not write to vector blob" — 63 transcripts
        were silently dropped from one real run before this was found. A
        read-only connection cannot take part in that: one writer, many
        readers, which is what SQLite is actually good at.

        The same applies locally: the MCP server and `share serve`/`notify`
        stay open for days alongside `session-recall index`, so they open
        read-only too, with `busy_timeout` to ride out short writes.
        WHY: docs/decisions/2026-12-12-local-mcp-read-only.md

        `shared` lets the connection move between threads. The hub serves
        each request on a new thread and keeps Stores in a pool, so one is
        used by many threads over its life — never by two at once."""
        path = Path(db_path)
        self.db_path = path
        self.read_only = read_only
        timeout = (
            busy_timeout_ms if busy_timeout_ms is not None else
            (DEFAULT_READ_BUSY_TIMEOUT_MS if read_only else DEFAULT_WRITE_BUSY_TIMEOUT_MS)
        )
        if read_only:
            if not path.exists():
                raise FileNotFoundError(
                    f"index at {path} does not exist yet: "
                    "run `session-recall index` to build it.")
            uri_path = (
                str(path)
                .replace("%", "%25")
                .replace("?", "%3F")
                .replace("#", "%23")
            )
            try:
                self.db = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True,
                                          check_same_thread=not shared)
            except sqlite3.OperationalError as exc:
                if not path.exists():
                    raise FileNotFoundError(
                        f"index at {path} does not exist yet: "
                        "run `session-recall index` to build it.") from exc
                raise RuntimeError(f"cannot open index at {path}: {exc}") from exc
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(path), check_same_thread=not shared)
        try:
            self.db.execute(f"PRAGMA busy_timeout={int(timeout)}")
            self.db.enable_load_extension(True)
            sqlite_vec.load(self.db)
            self.db.enable_load_extension(False)
            if read_only:
                self._assert_dim_matches(path)
                self._assert_schema_ready(path)
            else:
                self._schema()
                self._assert_dim_matches(path)
        except sqlite3.OperationalError as exc:
            self.db.close()
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                raise IndexBusyError(
                    f"index at {path} is locked by another writer "
                    f"(waited {int(timeout)} ms); retry shortly") from exc
            if read_only and not path.exists():
                raise FileNotFoundError(
                    f"index at {path} does not exist yet: "
                    "run `session-recall index` to build it.") from exc
            raise
        except BaseException:
            self.db.close()
            raise

    def _assert_schema_ready(self, db_path: Path) -> None:
        """A read-only handle cannot run CREATE/ALTER migrations. Check upfront
        that every table and column read queries depend on exists, so an empty
        or older-version database fails with a clear next step instead of a
        mid-query sqlite OperationalError."""
        tables = {
            row[0] for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not tables:
            raise SchemaOutdatedError(
                f"index at {db_path} is empty (no tables yet): "
                "run `session-recall index` to build it.")
        missing_tables = [t for t in _REQUIRED_READ_TABLES if t not in tables]
        if missing_tables:
            raise SchemaOutdatedError(
                f"index at {db_path} has an older or incomplete schema "
                f"(missing table(s): {', '.join(missing_tables)}): "
                "run `session-recall index` to migrate it.")
        missing_cols: list[str] = []
        chunk_cols = {row[1] for row in self.db.execute("PRAGMA table_info(chunks)")}
        for col in _COLS:
            if col not in chunk_cols:
                missing_cols.append(f"chunks.{col}")
        indexed_cols = {
            row[1] for row in self.db.execute("PRAGMA table_info(indexed_files)")
        }
        for col in ("path", "sig", "source"):
            if col not in indexed_cols:
                missing_cols.append(f"indexed_files.{col}")
        if missing_cols:
            raise SchemaOutdatedError(
                f"index at {db_path} has an older schema "
                f"(missing column(s): {', '.join(missing_cols)}): "
                "run `session-recall index` to migrate it.")

    def _assert_dim_matches(self, db_path: Path) -> None:
        """vec0 tables are fixed-width, so an index built with another embedder cannot
        serve these vectors. Say that here: further down the raw sqlite error is caught
        by the search degrade path and reported as an unreachable embedder, which sends
        the user to debug something that is not broken."""
        row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_chunks'"
        ).fetchone()
        if not row or not row[0]:
            return
        found = re.search(r"FLOAT\[(\d+)\]", row[0])
        if found and int(found.group(1)) != EMBED_DIM:
            raise RuntimeError(
                f"index at {db_path} stores {found.group(1)}-dimension vectors, but the "
                f"configured embedder produces {EMBED_DIM}. A different embedding model "
                f"needs its own index: delete that file and run `session-recall index` "
                f"to rebuild it.")

    def _schema(self):
        col_defs = ", ".join(
            (f"{c} INTEGER" if c in _INT_COLS else
             "source TEXT NOT NULL DEFAULT 'claude'" if c == "source" else
             f"{c} TEXT")
            for c in _COLS
        )
        self.db.execute(f"CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, {col_defs})")
        # v0.3 adds transcript provenance without rebuilding the (potentially
        # very large) vector index. Existing rows are Claude Code history.
        chunk_cols = {row[1] for row in self.db.execute("PRAGMA table_info(chunks)")}
        if "source" not in chunk_cols:
            self.db.execute(
                "ALTER TABLE chunks ADD COLUMN source TEXT NOT NULL DEFAULT 'claude'")
        self.db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0("
            f"chunk_id INTEGER PRIMARY KEY, embedding FLOAT[{EMBED_DIM}])")
        self.db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts_chunks USING fts5(text, chunk_id UNINDEXED)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS indexed_files("
            "path TEXT PRIMARY KEY, sig TEXT, source TEXT NOT NULL DEFAULT 'claude')")
        # index-wide facts, e.g. which embedding space the vectors live in —
        # per-file sigs drive re-embedding, this one lets SEARCH refuse to mix
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        indexed_cols = {row[1] for row in self.db.execute("PRAGMA table_info(indexed_files)")}
        if "source" not in indexed_cols:
            self.db.execute(
                "ALTER TABLE indexed_files ADD COLUMN source TEXT NOT NULL DEFAULT 'claude'")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_source_session "
            "ON chunks(source, session_id)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_file_path ON chunks(file_path)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_ts ON chunks(ts)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_source_ts ON chunks(source, ts)")
        # expand/step find an anchor's file by uuid, and by session_id with no
        # source. Without these both scanned every chunk: 4.3 s on a cold
        # connection over a 95k-chunk hub index, on every expand.
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_uuid ON chunks(uuid)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_session ON chunks(session_id)")
        # Per-session facts read from tool calls and metadata (repos.py): which
        # repos a session worked on and who opened it. Keyed by file_path like
        # chunks, so the per-file delete/re-index cycle keeps them in step;
        # repo_scans records which file signature they were computed from.
        # WHY: docs/decisions/2026-10-25-recall-for-registrar.md
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS session_repos(file_path TEXT, source TEXT, "
            "session_id TEXT, root TEXT, repo TEXT, touches INTEGER)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_repos_session "
            "ON session_repos(source, session_id)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_repos_file ON session_repos(file_path)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS session_info(file_path TEXT, source TEXT, "
            "session_id TEXT, started_by TEXT)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_info_session "
            "ON session_info(source, session_id)")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_info_file ON session_info(file_path)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS repo_scans(path TEXT PRIMARY KEY, sig TEXT)")
        self.db.commit()

    def add(self, chunk: Chunk, embedding: "list[float] | bytes | None") -> int:
        """Insert one chunk. `embedding` is either a fresh vector or an already
        serialized float32 blob (reused verbatim from a previous index of the
        same content — see index.index_corpus), or None for a row that is kept
        for provenance only (an automation heartbeat): it gets an fts row, so
        grep-style lookups and session counts see it, but no vector, so it
        can never surface as a semantic hit. Writes are NOT committed here:
        the caller owns the transaction boundary (one commit per file), so a
        failure mid-file rolls back to the previous good state instead of
        leaving a half-indexed transcript. Store.close() commits pending work."""
        vals = [getattr(chunk, c) for c in _COLS]
        cur = self.db.execute(
            f"INSERT INTO chunks({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))})", vals)
        cid = cur.lastrowid
        if embedding is not None:
            blob = (embedding if isinstance(embedding, bytes)
                    else sqlite_vec.serialize_float32(embedding))
            self.db.execute(
                "INSERT INTO vec_chunks(chunk_id, embedding) VALUES (?, ?)", (cid, blob))
        self.db.execute("INSERT INTO fts_chunks(text, chunk_id) VALUES (?, ?)", (chunk.text, cid))
        return cid

    def embeddings_by_hash(self, path: str) -> dict[str, bytes]:
        """content_hash -> serialized embedding for a file's current rows.
        Snapshot taken BEFORE delete_file: transcripts are append-only, so on
        re-index most chunks are unchanged and their vectors are reused verbatim
        instead of re-embedding the whole file.
        WHY: docs/decisions/2026-07-02-post-review-hardening.md"""
        return {h: e for h, e in self.db.execute(
            "SELECT c.content_hash, v.embedding FROM chunks c "
            "JOIN vec_chunks v ON v.chunk_id = c.id WHERE c.file_path = ?", (path,))}

    def embeddings_by_session(self, session_id: str, source: str,
                              embed_fp: str) -> dict[str, bytes]:
        """Reuse vectors when a transcript moves (for example into Codex's
        archive directory). Only rows whose file signature proves the current
        embedding space are eligible; the extractor version does not matter,
        a vector depends on the text and the embedder alone."""
        return {content_hash: embedding for content_hash, embedding in self.db.execute(
            "SELECT c.content_hash, v.embedding FROM chunks c "
            "JOIN vec_chunks v ON v.chunk_id = c.id "
            "JOIN indexed_files f ON f.path = c.file_path "
            "WHERE c.session_id = ? AND c.source = ? "
            "AND instr(f.sig, ?) > 0",
            (session_id, source, f":{embed_fp}:"),
        )}

    def delete_file(self, path: str):
        """Remove all chunks (+ their vec/fts rows) for a file. Called before
        re-indexing a changed file so a growing transcript does not accumulate
        duplicate chunks every time it is re-scanned. No-op for a new file.
        Not committed here — part of the caller's per-file transaction.

        All three deletes share ONE criterion (file_path) resolved inside the
        write transaction. The previous version snapshotted ids first and then
        swept chunks by file_path: a parallel indexer — every concurrent Claude
        Code session fires the freshness hook — could commit rows for the same
        file in that window, and the sweep deleted their chunks row while their
        vec/fts rows, absent from the stale snapshot, survived as orphans.
        WHY: docs/decisions/2026-07-27-orphaned-index-rows.md"""
        for table in ("vec_chunks", "fts_chunks"):
            self.db.execute(
                f"DELETE FROM {table} WHERE chunk_id IN "
                "(SELECT id FROM chunks WHERE file_path = ?)", (path,))
        self.db.execute("DELETE FROM chunks WHERE file_path = ?", (path,))
        self._delete_session_facts(path)

    def _delete_session_facts(self, path: str) -> None:
        self.db.execute("DELETE FROM session_repos WHERE file_path = ?", (path,))
        self.db.execute("DELETE FROM session_info WHERE file_path = ?", (path,))
        self.db.execute("DELETE FROM repo_scans WHERE path = ?", (path,))

    def replace_session_facts(self, path: str, source: str,
                              sessions: dict[str, tuple[list[tuple[str, int]], str]],
                              sig: str) -> None:
        """Swap one file's session facts for a fresh scan.

        `sessions` is session_id -> ([(root, touches), ...], started_by). Not
        committed here — rides the caller's per-file transaction."""
        self._delete_session_facts(path)
        for session_id, (repos, started_by) in sessions.items():
            for root, touches in repos:
                self.db.execute(
                    "INSERT INTO session_repos(file_path, source, session_id, root, "
                    "repo, touches) VALUES (?, ?, ?, ?, ?, ?)",
                    (path, source, session_id, root,
                     os.path.basename(root.rstrip("/")), touches))
            self.db.execute(
                "INSERT INTO session_info(file_path, source, session_id, started_by) "
                "VALUES (?, ?, ?, ?)", (path, source, session_id, started_by))
        self.db.execute(
            "INSERT INTO repo_scans(path, sig) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET sig = excluded.sig", (path, sig))

    def repo_scan_sig(self, path: str) -> "str | None":
        row = self.db.execute(
            "SELECT sig FROM repo_scans WHERE path = ?", (path,)).fetchone()
        return row[0] if row else None

    def session_repos(self, keys) -> dict[tuple[str, str], list[dict]]:
        """(source, session_id) -> [{"repo", "path", "touches"}], most-touched
        first. A session spread over several files sums its touches."""
        out: dict[tuple[str, str], list[dict]] = {}
        for source, session_id in set(keys):
            rows = self.db.execute(
                "SELECT root, repo, SUM(touches) t FROM session_repos "
                "WHERE source = ? AND session_id = ? GROUP BY root "
                "ORDER BY t DESC, root", (source, session_id)).fetchall()
            out[(source, session_id)] = [
                {"repo": repo, "path": root, "touches": int(t or 0)}
                for root, repo, t in rows]
        return out

    def started_by(self, source: str, session_id: str) -> "str | None":
        row = self.db.execute(
            "SELECT started_by FROM session_info WHERE source = ? AND session_id = ? "
            "ORDER BY started_by = 'user' LIMIT 1", (source, session_id)).fetchone()
        return row[0] if row else None

    def sessions_touching(self, root: str | None = None,
                          repo: str | None = None) -> set[tuple[str, str]]:
        """(source, session_id) of sessions attributed to a repo root or label."""
        if root:
            rows = self.db.execute(
                "SELECT DISTINCT source, session_id FROM session_repos WHERE root = ?",
                (owning_repo(root),)).fetchall()
        elif repo:
            rows = self.db.execute(
                "SELECT DISTINCT source, session_id FROM session_repos "
                "WHERE repo = ? COLLATE NOCASE", (repo,)).fetchall()
        else:
            return set()
        return {(s, sid) for s, sid in rows}

    def prune_deleted(self, source: str | None = None) -> int:
        """Drop index rows for transcripts that no longer exist on disk.

        ``source`` limits reconciliation to one producer; this matters for a
        source-selective refresh. A deleted
        file is never re-visited by index_corpus (it only walks existing files), so
        without this its chunks linger forever — polluting recall_search results and
        (pre-resilience) crashing grep on open(). Returns the number of files pruned.
        WHY: docs/decisions/2026-06-27-grep-resilient-to-deleted-transcripts.md"""
        source_sql = " WHERE source = ?" if source else ""
        params = (source,) if source else ()
        # cursor rows key on virtual paths (cursor:<composerId>) that never
        # exist on disk — their reconciliation lives in cursor.index_cursor,
        # against Cursor's own catalog
        gone = [r[0] for r in self.db.execute(
                f"SELECT path FROM indexed_files{source_sql}", params).fetchall()
                if not r[0].startswith("cursor:") and not Path(r[0]).exists()]
        for path in gone:
            self.delete_file(path)  # chunks + vec + fts
            self.db.execute("DELETE FROM indexed_files WHERE path = ?", (path,))
        self.db.commit()
        return len(gone)

    @staticmethod
    def _filters(scope_root: str | None, source: str | None,
                 start_ts: int | None = None, end_ts: int | None = None,
                 *, alias: str = "c",
                 project: str | None = None,
                 roles: "tuple[str, ...] | None" = None) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        if roles:
            # Which kinds of turn may rank. Summaries and automation rows stay
            # in the table for the status board; recall_search names the roles
            # it wants. WHY: docs/decisions/2026-11-08-recall-noise-recency-subchunks.md
            clauses.append(f"{alias}.role IN ({', '.join('?' * len(roles))})")
            params.extend(roles)
        touched = (f"EXISTS (SELECT 1 FROM session_repos r WHERE r.source = {alias}.source "
                   f"AND r.session_id = {alias}.session_id AND ")
        scope, scope_params = scope_clause(f"{alias}.cwd", scope_root)
        if scope:
            # Launched in the repo, OR worked on it from somewhere else.
            clauses.append(f"({scope} OR {touched}r.root = ?))")
            params.extend(scope_params)
            params.append(owning_repo(scope_root))
        if project:
            clauses.append(f"({alias}.project = ? COLLATE NOCASE OR "
                           f"{touched}r.repo = ? COLLATE NOCASE))")
            params.extend([project, project])
        if source:
            clauses.append(f"{alias}.source = ?")
            params.append(source)
        if start_ts is not None:
            clauses.append(f"{alias}.ts >= ?")
            params.append(start_ts)
        elif end_ts is not None:
            # Unknown timestamps are not evidence that a turn happened before
            # an upper bound, so exclude ts=0 from date-filtered queries.
            clauses.append(f"{alias}.ts > 0")
        if end_ts is not None:
            clauses.append(f"{alias}.ts < ?")
            params.append(end_ts)
        return " AND ".join(clauses), params

    def knn(self, query_vec: list[float], n: int, scope_root: str | None = None,
            source: str | None = None, start_ts: int | None = None,
            end_ts: int | None = None,
            project: str | None = None,
            roles: "tuple[str, ...] | None" = None) -> list[tuple[int, float]]:
        clause, params = self._filters(scope_root, source, start_ts, end_ts,
                                       project=project, roles=roles)
        if not clause:
            # The IN-subquery is not a filter, it is the orphan guard: a vec row
            # whose chunk is gone is not a candidate. Scoped queries got this for
            # free from their prefilter; unscoped ones read vec_chunks straight and
            # handed dangling ids to get_chunk.
            # WHY: docs/decisions/2026-07-27-orphaned-index-rows.md
            rows = self.db.execute(
                "SELECT chunk_id, distance FROM vec_chunks "
                "WHERE embedding MATCH ? AND k = ? "
                "AND chunk_id IN (SELECT id FROM chunks) ORDER BY distance",
                (sqlite_vec.serialize_float32(query_vec), n)).fetchall()
            return [(r[0], r[1]) for r in rows]
        # sqlite-vec supports an IN-subquery prefilter on the vec0 primary key.
        # Keep the metadata predicate inside that subquery: filtering only
        # after a global top-k can starve a small source/repo, while asking for
        # the whole corpus exceeds sqlite-vec 0.1.9's k<=4096 limit.
        rows = self.db.execute(
            f"SELECT chunk_id, distance FROM vec_chunks "
            f"WHERE embedding MATCH ? AND k = ? "
            f"AND chunk_id IN (SELECT c.id FROM chunks c WHERE {clause}) "
            f"ORDER BY distance",
            (sqlite_vec.serialize_float32(query_vec), n, *params)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def fts(self, query: str, n: int, scope_root: str | None = None,
            source: str | None = None, start_ts: int | None = None,
            end_ts: int | None = None, project: str | None = None,
            roles: "tuple[str, ...] | None" = None) -> list[int]:
        match = fts_match(query)
        if not match:
            return []
        clause, params = self._filters(scope_root, source, start_ts, end_ts,
                                       project=project, roles=roles)
        # ORDER BY rank (bm25, best first) — without it FTS5 returns rowid order
        # and LIMIT keeps an arbitrary oldest slice instead of the best matches.
        if not clause:
            # JOIN, not a plain scan: same orphan guard as knn above — an fts row
            # outliving its chunk must not become a candidate.
            rows = self.db.execute(
                "SELECT fts_chunks.chunk_id FROM fts_chunks "
                "JOIN chunks c ON c.id = fts_chunks.chunk_id "
                "WHERE fts_chunks MATCH ? ORDER BY fts_chunks.rank LIMIT ?",
                (match, n)).fetchall()
            return [r[0] for r in rows]
        # Scoped: filter applies BEFORE limit via JOIN — exact, no over-fetch.
        rows = self.db.execute(
            f"SELECT fts_chunks.chunk_id FROM fts_chunks "
            f"JOIN chunks c ON c.id = fts_chunks.chunk_id "
            f"WHERE fts_chunks MATCH ? AND {clause} ORDER BY fts_chunks.rank LIMIT ?",
            (match, *params, n)).fetchall()
        return [r[0] for r in rows]

    def get_chunk(self, chunk_id: int) -> "Chunk | None":
        """None when the chunk is gone. Absence is a normal outcome, not a bug: a
        background reindex deletes rows while a search is in flight, so the id a
        caller holds can die between candidate selection and this read."""
        row = self.db.execute(
            f"SELECT {', '.join(_COLS)} FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        if row is None:
            return None
        data = dict(zip(_COLS, row))
        for k in ("ts", "byte_offset", "byte_len", "turn_index"):
            data[k] = int(data[k])
        return Chunk(**data)

    def get_chunks(self, chunk_ids) -> "dict[int, Chunk]":
        """Batched get_chunk: ids that died mid-search are simply absent."""
        ids = list(chunk_ids)
        out: dict[int, Chunk] = {}
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            for row in self.db.execute(
                    f"SELECT id, {', '.join(_COLS)} FROM chunks "
                    f"WHERE id IN ({', '.join('?' * len(batch))})", batch):
                data = dict(zip(_COLS, row[1:]))
                for k in _INT_COLS:
                    data[k] = int(data[k])
                out[row[0]] = Chunk(**data)
        return out

    def recent_sessions(self, scope_root: str | None, limit: int,
                        source: str | None = None, start_ts: int | None = None,
                        end_ts: int | None = None,
                        project: str | None = None) -> list[tuple]:
        """Sessions by most-recent activity (max ts), optionally scoped to a repo.
        Returns (source, session_id, project, last_ts, turns). Tiebreaks make
        equal-timestamp ordering deterministic."""
        clause, params = self._filters(
            scope_root, source, start_ts, end_ts, alias="chunks", project=project)
        where = f" WHERE {clause}" if clause else ""
        # turns counts turns, not rows: a long turn is several sub-chunks.
        return self.db.execute(
            f"SELECT source, session_id, project, max(ts) AS last_ts, "
            f"count(DISTINCT uuid) AS turns "
            f"FROM chunks{where} GROUP BY source, session_id "
            f"ORDER BY last_ts DESC, source, session_id LIMIT ?",
            (*params, limit)).fetchall()

    def first_user_text(self, session_id: str, source: str | None = None) -> str:
        """The session's earliest user prompt — a human label for the session.
        A session made only of heartbeats has no prompt; its first heartbeat
        is the best label there is."""
        source_sql = " AND source = ?" if source else ""
        params = (session_id, source) if source else (session_id,)
        row = self.db.execute(
            "SELECT text FROM chunks WHERE session_id = ? "
            "AND role IN ('user', 'automation') "
            f"{source_sql} ORDER BY role = 'user' DESC, turn_index LIMIT 1",
            params).fetchone()
        return row[0] if row else ""

    def session_texts(self, session_id: str, source: str, role: str,
                      newest: bool, limit: int) -> list[str]:
        """A session's surface texts of one role, oldest or newest first."""
        order = "ts DESC, turn_index DESC" if newest else "ts, turn_index"
        return [r[0] for r in self.db.execute(
            "SELECT text FROM chunks WHERE session_id = ? AND source = ? AND role = ? "
            f"ORDER BY {order} LIMIT ?", (session_id, source, role, limit)).fetchall()]

    def latest_branch(self, session_id: str, source: str) -> str:
        row = self.db.execute(
            "SELECT git_branch FROM chunks WHERE session_id = ? AND source = ? "
            "AND git_branch IS NOT NULL AND git_branch != '' "
            "ORDER BY ts DESC LIMIT 1", (session_id, source)).fetchone()
        return row[0] if row else ""

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        # Not committed here — rides the caller's transaction, like mark_indexed
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def refresh_embed_meta(self, fingerprint: str) -> bool:
        """Attest the embedding space only when EVERY indexed unit agrees.

        The database is shared by Claude, Codex, Cursor and meta docs.  A
        source-selective refresh must therefore never move the global marker
        merely because the selected source finished cleanly: untouched rows
        may still contain vectors from the previous model.  Signatures for all
        current producers contain ``:<provider/model/dim>:``; anything else is
        conservatively treated as mixed until its producer refreshes it.

        Returns True when the whole index is homogeneous.  The write is not
        committed here so callers can keep their normal transaction boundary.
        """
        needle = f":{fingerprint}:"
        mixed = self.db.execute(
            "SELECT 1 FROM indexed_files "
            "WHERE sig IS NULL OR instr(sig, ?) = 0 LIMIT 1",
            (needle,),
        ).fetchone()
        value = fingerprint if mixed is None else "mixed"
        self.set_meta("embed_fp", value)
        return mixed is None

    def mark_indexed(self, path: str, sig: str, source: str = "claude"):
        # Not committed here — joins the caller's per-file transaction, so the
        # "indexed" marker can never outlive a rolled-back set of chunks.
        self.db.execute(
            "INSERT INTO indexed_files(path, sig, source) VALUES (?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET sig = excluded.sig, source = excluded.source",
            (path, sig, source))

    def is_indexed(self, path: str, sig: str) -> bool:
        return self.stored_sig(path) == sig

    def stored_sig(self, path: str) -> "str | None":
        row = self.db.execute("SELECT sig FROM indexed_files WHERE path = ?", (path,)).fetchone()
        return row[0] if row else None

    def indexed_source(self, path: str) -> "str | None":
        row = self.db.execute(
            "SELECT source FROM indexed_files WHERE path = ?", (path,)).fetchone()
        return row[0] if row else None

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def close(self):
        if not self.read_only:
            self.db.commit()  # no-op when nothing is pending; saves ad-hoc writers
        self.db.close()


def corpus_summary(store: Store, top_n: int = 3) -> dict:
    """What the index actually holds, for the line printed after `index`.

    A chunk count means nothing to someone who just installed this. Sessions, the
    span they cover and the split across engines do — especially the split, since a
    shared Claude + Codex history is the point of the tool and a chunk total hides it
    completely.
    """
    chunks, sessions, first, last = store.db.execute(
        "SELECT COUNT(*), COUNT(DISTINCT session_id), MIN(ts), MAX(ts) "
        "FROM chunks WHERE ts > 0").fetchone()
    by_source = dict(store.db.execute(
        "SELECT source, COUNT(DISTINCT session_id) FROM chunks GROUP BY source"))
    top_projects = store.db.execute(
        "SELECT project, COUNT(*) c FROM chunks WHERE project IS NOT NULL "
        "GROUP BY project ORDER BY c DESC LIMIT ?", (top_n,)).fetchall()
    return {
        "chunks": chunks or 0,
        "sessions": sessions or 0,
        "by_source": by_source,
        "span_days": round((last - first) / 86400) if first and last else 0,
        "top_projects": [(p, c) for p, c in top_projects],
    }
