# src/session_recall/server.py
import os
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from .config import DB_PATH
from .store import (
    DBOperationalError,
    DEFAULT_READ_BUSY_TIMEOUT_MS,
    IndexBusyError,
    SchemaOutdatedError,
    Store,
)
from .embed import make_embedder
from .rerank import make_reranker
from .retrieve import Recall, SearchResult, metadocs_configured
from .timefmt import date_range_to_epoch, humanize_ts

mcp = FastMCP("session-recall")
# WHY: docs/decisions/2026-12-12-local-mcp-read-only.md
BUSY_TIMEOUT_MS = DEFAULT_READ_BUSY_TIMEOUT_MS
_recall: Recall | None = None
_recall_handle: tuple[object, Path, tuple[int, int]] | None = None


def _adict(a) -> dict:
    # Enrich an Anchor with a human-readable timestamp; `when` stays the raw epoch
    # for sorting, `when_human` makes "now vs old" legible at the tool boundary.
    d = asdict(a)
    d["when_human"] = humanize_ts(a.when, int(time.time()))
    # A solo index has exactly one owner, so the field would be a null on every
    # anchor forever. Dropped rather than sent: an agent reading "owner": null
    # ten times learns nothing, and the hub keeps the field meaningful.
    if d.get("owner") is None:
        d.pop("owner", None)
    if d.get("repos") is None:
        d.pop("repos", None)
    if d.get("stale") is None:
        d.pop("stale", None)
    return d


# One turn of a compacted session's recap averages ~23 KB and reaches 70 KB;
# five such turns from one expand_around filled a client's context for a fact
# that sits in the first lines. Turns are cut to this many characters unless
# the caller asks for full=true.
# WHY: docs/decisions/2026-12-12-loud-degrade-rrf-lean-answers.md
TURN_CHARS = 2000


def _notice(degraded: str | None) -> str | None:
    """The line the calling model is told to pass on. `degraded` alone was easy
    to read past: the user learned that recall was degraded only when results
    got worse."""
    if not degraded:
        return None
    return ("TELL THE USER in your reply: session-recall is running degraded — "
            "state the reason from this note: " + degraded)


def _turns(turns, full: bool) -> list[dict]:
    out = []
    for t in turns:
        d = asdict(t)
        text = d.get("content") or ""
        if not full and len(text) > TURN_CHARS:
            d["content"] = (text[:TURN_CHARS] + f"\n…[truncated: {len(text) - TURN_CHARS} "
                            "more chars; pass full=true for the whole turn]")
        out.append(d)
    return out


class _EmptyRecall:
    """Placeholder returned while the local index does not exist yet (first
    launch before `session-recall index`, or after the DB file was deleted).
    Keeps the MCP server alive without creating or writing to index.db, so it
    never races with a concurrent indexer."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._reason = (
            f"index not built yet ({self.db_path} does not exist) — "
            "run `session-recall index` to populate it")

    def recall_search(self, query: str, **kwargs):
        return SearchResult([], degraded=self._reason)

    def recent_sessions(self, **kwargs) -> list[dict]:
        return []

    def grep(self, pattern: str, session_id: str | None = None, **kwargs) -> SearchResult:
        return SearchResult([], degraded=self._reason)

    def keyword(self, pattern: str, **kwargs) -> list:
        return []

    def expand_around(self, session_id: str, uuid: str, before: int = 2,
                      after: int = 2, source: str | None = None) -> list:
        return []

    def step(self, session_id: str, uuid: str, direction: str, count: int = 1,
             source: str | None = None) -> list:
        if count < 0:
            raise ValueError(f"count must be non-negative, got {count!r}")
        if direction not in ("next", "prev"):
            raise ValueError(f"direction must be 'next' or 'prev', got {direction!r}")
        return []


def _db_stat(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _close_recall(recall) -> None:
    store = getattr(recall, "store", None)
    if store is not None:
        try:
            store.close()
        except Exception:
            pass


_SQLITE_OP_ERRORS = (sqlite3.OperationalError, DBOperationalError)


def _translate_db_error(exc: Exception) -> Exception:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return IndexBusyError(
            f"index at {DB_PATH} is locked by another writer "
            f"(waited {BUSY_TIMEOUT_MS} ms); retry shortly")
    return exc


def _call(method: str, *args, **kwargs):
    """Run one read method on the active recall handle, translating SQLite lock
    timeouts into IndexBusyError in one place."""
    try:
        return getattr(_r(), method)(*args, **kwargs)
    except _SQLITE_OP_ERRORS as exc:
        raise _translate_db_error(exc) from exc


def build_recall():
    """The local index (read-only), or the team hub when this machine has joined one.

    The five tools below do not change shape either way — that is the point.
    A member's agent asks the same questions and gets the same answers; only
    the corpus is bigger and the embedding happens on the server.

    The local MCP server lives for days alongside `session-recall index`, so it
    opens the local SQLite database read-only and never creates it on startup.
    WHY: docs/decisions/2026-12-12-local-mcp-read-only.md
    """
    from .hub.client import HubConfig
    cfg = HubConfig.load()
    # A guest key only asks the hub's explorer; the rest of this machine's
    # recall stays solo, over its own sessions (see `explore` below).
    if cfg is not None and cfg.scope != "guest":
        from .hub.remote import RemoteRecall
        return RemoteRecall(cfg)
    try:
        store = Store(DB_PATH, read_only=True, busy_timeout_ms=BUSY_TIMEOUT_MS)
    except FileNotFoundError:
        return _EmptyRecall(DB_PATH)
    except _SQLITE_OP_ERRORS as exc:
        if not Path(DB_PATH).exists():
            return _EmptyRecall(DB_PATH)
        raise _translate_db_error(exc) from exc
    return Recall(store, make_embedder(), make_reranker(),
                  metadocs=metadocs_configured())


def _guest_hub():
    """The hub a guest key may ask, or None (solo or member install)."""
    from .hub.client import HubConfig
    cfg = HubConfig.load()
    if cfg is None or cfg.scope != "guest":
        return None
    from .hub.remote import RemoteRecall
    return RemoteRecall(cfg)


def _r() -> Recall:
    # Lazy single-instance init with inode tracking for the local read-only
    # handle. Assumes single-threaded asyncio use (the FastMCP event loop).
    global _recall, _recall_handle
    if _recall is not None:
        if _recall_handle is None or _recall_handle[0] is not _recall:
            return _recall
        _, path, key = _recall_handle
        current = _db_stat(DB_PATH)
        if path == Path(DB_PATH) and current == key:
            return _recall
        # DB file was deleted, replaced (new inode), or DB_PATH changed: close
        # the stale fd so we never serve phantom rows from an unlinked inode or
        # miss a rebuilt index.
        _close_recall(_recall)
        _recall = None
        _recall_handle = None

    before = _db_stat(DB_PATH)
    built = build_recall()
    if isinstance(built, _EmptyRecall):
        # Never cache absence: once `session-recall index` creates the DB, the
        # next call opens it without restarting the MCP server.
        return built
    _recall = built
    key = before or _db_stat(DB_PATH)
    if getattr(built, "store", None) is not None and key is not None:
        _recall_handle = (built, Path(DB_PATH), key)
    else:
        _recall_handle = None
    return _recall


@mcp.tool()
def recall_search(query: str, k: int = 10, scope_cwd: str | None = None,
                  source: str | None = None, start_date: str | None = None,
                  end_date: str | None = None, timezone: str | None = None,
                  on_date: str | None = None, project: str | None = None,
                  per_session: int = 2, include_summaries: bool = False,
                  recent_first: bool | None = None) -> dict:
    """Semantically search past Claude Code, Codex, Cursor and Antigravity sessions.

    Returns {"anchors": [...ranked anchors...], "degraded": null | str}, plus
    "notice" when degraded is set — a line you MUST pass on to the user.

    Ranking is relevance (score). When the query asks for what is current
    ("последний", "сейчас", "latest", "now", ...) or recent_first=true, newer
    turns get a recency bonus on top, so the order may differ from the score
    order; recent_first=false turns that off. A hit with "stale": true is a
    meta-docs record older than 30 days — prefer a newer transcript turn
    that says otherwise. Automation heartbeats never rank; compacted-session
    summaries ("This session is being continued…") are left out unless
    include_summaries=true, since every fact in them also lives in the turns
    they summarize. A long turn is returned once, as its best-matching part.

    degraded is non-null when a part of the search did not work. "fts-only": the
    embedding provider was unreachable and the search fell back to literal keyword
    matching — semantic ranking is OFF, so a thin result set means "not phrased
    this way in the transcript", NOT "not in the history"; retry with the exact
    identifiers you expect (error strings, symbols, file names) and treat a miss
    as inconclusive. "no-rerank": the reranker did not respond — hits are real
    but in a cruder order, so look further down the list. Either way, tell the
    user which part failed (the "notice" field says it in one line).

    Each anchor: project = the folder the session was launched in; repos = the
    repos that session actually worked on (from its tool calls), most-touched
    first — use repos to say which project a hit belongs to.

    scope_cwd: pass your current working directory to restrict results to the
    current project/repo (worktrees collapse to the repo root; sessions that
    worked on the repo from another folder are included). Omit it for a
    global, cross-project search.
    project: a repo/project name (e.g. "payments"). Matches sessions that
    actually worked on that repo — by their tool calls, wherever they were
    launched — plus sessions launched in a folder of that name.
    per_session: at most this many hits per session before other sessions get
    the slots (back-filled when history is narrow); 0 = no cap.
    include_summaries: also rank compacted-session summaries (default false).
    recent_first: true = add the recency bonus, false = never, omit = only when
    the query asks for what is current.
    source: optionally restrict to "claude", "codex", "cursor", or "antigravity";
    omit for the shared index.
    start_date/end_date: inclusive local calendar dates (YYYY-MM-DD). Either may
    be omitted for an open-ended range.
    on_date: shorthand for one local calendar day; cannot be combined with a range.
    timezone: IANA timezone override; omit it to use the user's computer timezone.
    """
    start_ts, end_ts = date_range_to_epoch(
        start_date, end_date, timezone, on_date=on_date)
    hits = _call(
        "recall_search", query, k=k, scope_cwd=scope_cwd, source=source,
        start_ts=start_ts, end_ts=end_ts, project=project,
        per_session=per_session, include_summaries=include_summaries,
        recent_first=recent_first)
    degraded = getattr(hits, "degraded", None)
    out = {"anchors": [_adict(a) for a in hits], "degraded": degraded}
    if degraded:
        out["notice"] = _notice(degraded)
    return out


@mcp.tool()
def expand_around(session_id: str, uuid: str, before: int = 2, after: int = 2,
                  source: str | None = None, full: bool = False) -> list[dict]:
    """Return the raw turns around an anchor (tool calls, outputs, thinking).

    Each turn is cut to its first 2000 characters, with a marker saying how
    much was left out; pass full=true only when you need a whole long turn
    (prefer before=0, after=0 with it — a compacted-session recap can be 70 KB).
    """
    return _turns(_call(
        "expand_around", session_id, uuid, before, after, source=source), full)


@mcp.tool()
def step(session_id: str, uuid: str, direction: str, count: int = 1,
         source: str | None = None, full: bool = False) -> list[dict]:
    """Walk to an adjacent turn ('next' or 'prev').

    Returns ONE turn: the count-th one in that direction (count=3 skips two),
    not a run of turns — use expand_around for a window. The turn is cut to
    2000 characters unless full=true.
    """
    return _turns(_call(
        "step", session_id, uuid, direction, count, source=source), full)


@mcp.tool()
def grep(pattern: str, session_id: str | None = None, scope_cwd: str | None = None,
         source: str | None = None, limit: int = 20,
         start_date: str | None = None, end_date: str | None = None,
         timezone: str | None = None, on_date: str | None = None,
         project: str | None = None) -> dict:
    """On-demand literal substring scan over raw session transcripts, freshest first.

    Returns {"anchors": [...], "degraded": null | str}, plus "notice" when
    degraded is set — a line you MUST pass on to the user.

    Scans every indexed transcript (including tool outputs and turns filtered
    out of semantic chunks) using a byte prefilter so it usually finishes in
    milliseconds to a couple of seconds. If a very large archive exceeds the
    protective time budget, returns the freshest matches found so far with
    `degraded` set ("partial: ...") instead of timing out — treat a miss as
    inconclusive and narrow by project, scope_cwd, source, or date range.

    scope_cwd: pass your current working directory to restrict the scan to the
    current project/repo; omit for a global scan.
    project: a repo/project name (e.g. "payments"). Matches sessions that
    actually worked on that repo — by their tool calls, wherever they were
    launched — plus sessions launched in a folder of that name.
    source: optionally restrict to "claude", "codex", "cursor", or "antigravity".
    limit: maximum number of matches returned (default 20; raise it only when
    you need to count or list every occurrence).
    start_date/end_date: inclusive local calendar dates (YYYY-MM-DD).
    on_date: shorthand for one local calendar day; cannot be combined with a range.
    timezone: IANA timezone override; omit it to use the user's computer timezone.
    """
    start_ts, end_ts = date_range_to_epoch(
        start_date, end_date, timezone, on_date=on_date)
    hits = _call(
        "grep", pattern, session_id, scope_cwd=scope_cwd, source=source,
        limit=limit, start_ts=start_ts, end_ts=end_ts, project=project)
    degraded = getattr(hits, "degraded", None)
    out = {"anchors": [_adict(a) for a in hits], "degraded": degraded}
    if degraded:
        out["notice"] = _notice(degraded)
    return out


@mcp.tool()
def recent_sessions(scope_cwd: str | None = None, limit: int = 10,
                    source: str | None = None, start_date: str | None = None,
                    end_date: str | None = None,
                    timezone: str | None = None,
                    on_date: str | None = None,
                    project: str | None = None) -> list[dict]:
    """List the most recently active past sessions, freshest first — use to see
    who is working on what right now, the current state of work, and how fresh
    the index is (the top entry's last_activity_human is the effective
    freshness). Also surfaces the sessions of a thread split across
    resume-created session_ids so you can reassemble the arc.

    scope_cwd: pass your current working directory to restrict to the current
    project/repo (worktrees collapse to the repo root); omit for all projects.
    project: a repo/project name (e.g. "payments"). Matches sessions that
    actually worked on that repo — by their tool calls, wherever they were
    launched — plus sessions launched in a folder of that name.
    source: optionally restrict to "claude", "codex", "cursor", or "antigravity".
    start_date/end_date: inclusive local calendar dates (YYYY-MM-DD).
    on_date: shorthand for one local calendar day; cannot be combined with a range.
    timezone: IANA timezone override; omit it to use the user's computer timezone.
    Each entry: source (the agent: claude/codex/cursor/antigravity), session_id,
    project (launch folder), repos ([{repo, path, touches}] actually worked on,
    most first), git_branch, started_by ("user" | "agent" — another session or a
    program opened it | "automation" — a scheduled heartbeat; inferred from
    transcript metadata), turns, last_activity (epoch), last_activity_human,
    active (a turn in the last 10 minutes), label (the first real ask),
    last_user (the latest ask), last_assistant (the latest answer).
    """
    start_ts, end_ts = date_range_to_epoch(
        start_date, end_date, timezone, on_date=on_date)
    return _call(
        "recent_sessions", scope_cwd=scope_cwd, limit=limit, source=source,
        start_ts=start_ts, end_ts=end_ts, project=project)


@mcp.tool()
def explore(question: str, scope_cwd: str | None = None,
            project: str | None = None, source: str | None = None,
            debug: bool = False) -> dict:
    """Ask a research agent to dig through past sessions and answer with citations.

    Slower than recall_search (roughly 10-60 s) but does the reading for you:
    it searches with several phrasings, greps exact identifiers, reads the
    turns around promising hits, and returns {"answer", "evidence", ...}.
    Each evidence item carries session_id + uuid — pass them to expand_around
    to verify a claim before acting on it. Use it for "why / how did we / what
    was decided" questions; use recall_search when you only need a pointer.

    Runs on a local model (the team hub's, or SESSION_RECALL_EXPLORE_URL on a
    solo install); returns {"error": ...} when no model is configured. With a
    guest key it asks the hub and returns {"answer", "sources"} only: there
    are no session ids to expand.
    scope_cwd / project / source narrow the search exactly as in recall_search.
    debug: also return "tool_calls", the agent's own search trace (off by
    default — it is 1.5-3 KB you rarely need).
    A "notice" field means a part of the search was down: pass it on to the user.
    """
    return _lean(_explore(question, scope_cwd, project, source), debug)


def _lean(result: dict, debug: bool) -> dict:
    if not debug:
        result.pop("tool_calls", None)
    if result.get("degraded"):
        result["notice"] = _notice(result["degraded"])
    return result


def _explore(question, scope_cwd, project, source) -> dict:
    from . import explore as explorer
    try:
        recall = _guest_hub() or _r()
    except (SchemaOutdatedError, IndexBusyError, RuntimeError) as failure:
        return {"error": str(failure)}
    except _SQLITE_OP_ERRORS as failure:
        return {"error": str(_translate_db_error(failure))}
    if hasattr(recall, "explore"):
        from .hub.client import HubError
        try:
            return recall.explore(question, scope_cwd=scope_cwd, project=project,
                                  source=source)
        except HubError as failure:
            return {"error": str(failure)}
    llm = explorer.ChatLLM.from_env()
    if llm is None:
        return {"error": "explorer not configured: set SESSION_RECALL_EXPLORE_URL "
                         "to an OpenAI-compatible /v1 endpoint (e.g. llama-server)"}
    try:
        return explorer.explore(recall, question, llm, scope_cwd=scope_cwd,
                                project=project, source=source)
    except (explorer.ExploreError, SchemaOutdatedError, IndexBusyError) as failure:
        return {"error": str(failure)}
    except _SQLITE_OP_ERRORS as failure:
        return {"error": str(_translate_db_error(failure))}


def main():
    mcp.run()


if __name__ == "__main__":
    main()
