# src/session_recall/server.py
import time
from dataclasses import asdict
from mcp.server.fastmcp import FastMCP
from .config import DB_PATH
from .store import Store
from .embed import make_embedder
from .rerank import make_reranker
from .retrieve import Recall
from .timefmt import date_range_to_epoch, humanize_ts

mcp = FastMCP("session-recall")
_recall: Recall | None = None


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


def build_recall():
    """The local index, or the team hub when this machine has joined one.

    The five tools below do not change shape either way — that is the point.
    A member's agent asks the same questions and gets the same answers; only
    the corpus is bigger and the embedding happens on the server.

    Deciding here (rather than per tool) keeps the solo install untouched: no
    hub config, no import, no behaviour change.
    """
    from .hub.client import HubConfig
    cfg = HubConfig.load()
    # A guest key only asks the hub's explorer; the rest of this machine's
    # recall stays solo, over its own sessions (see `explore` below).
    if cfg is not None and cfg.scope != "guest":
        from .hub.remote import RemoteRecall
        return RemoteRecall(cfg)
    return Recall(Store(DB_PATH), make_embedder(), make_reranker())


def _guest_hub():
    """The hub a guest key may ask, or None (solo or member install)."""
    from .hub.client import HubConfig
    cfg = HubConfig.load()
    if cfg is None or cfg.scope != "guest":
        return None
    from .hub.remote import RemoteRecall
    return RemoteRecall(cfg)


def _r() -> Recall:
    # Lazy single-instance init. Assumes single-threaded asyncio use (the FastMCP
    # event loop); the None-check race is benign under CPython's GIL for a local
    # single-user server.
    global _recall
    if _recall is None:
        _recall = build_recall()
    return _recall


@mcp.tool()
def recall_search(query: str, k: int = 10, scope_cwd: str | None = None,
                  source: str | None = None, start_date: str | None = None,
                  end_date: str | None = None, timezone: str | None = None,
                  on_date: str | None = None, project: str | None = None,
                  per_session: int = 2, include_summaries: bool = False,
                  recent_first: bool | None = None) -> dict:
    """Semantically search past Claude Code, Codex, Cursor and Antigravity sessions.

    Returns {"anchors": [...ranked anchors...], "degraded": null | str}.

    Ranking is relevance (score). When the query asks for what is current
    ("последний", "сейчас", "latest", "now", ...) or recent_first=true, newer
    turns get a recency bonus on top, so the order may differ from the score
    order; recent_first=false turns that off. A hit with "stale": true is a
    meta-docs record older than 30 days — prefer a newer transcript turn
    that says otherwise. Automation heartbeats never rank; compacted-session
    summaries ("This session is being continued…") are left out unless
    include_summaries=true, since every fact in them also lives in the turns
    they summarize. A long turn is returned once, as its best-matching part.

    degraded is non-null when the embedding provider was unreachable and the search
    fell back to literal keyword matching: semantic ranking is OFF, so a thin result
    set means "not phrased this way in the transcript", NOT "not in the history".
    Retry with the exact identifiers you expect (error strings, symbols, file names),
    tell the user the search is degraded, and treat a miss as inconclusive.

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
    hits = _r().recall_search(
        query, k=k, scope_cwd=scope_cwd, source=source,
        start_ts=start_ts, end_ts=end_ts, project=project,
        per_session=per_session, include_summaries=include_summaries,
        recent_first=recent_first)
    return {"anchors": [_adict(a) for a in hits],
            "degraded": getattr(hits, "degraded", None)}


@mcp.tool()
def expand_around(session_id: str, uuid: str, before: int = 2, after: int = 2,
                  source: str | None = None) -> list[dict]:
    """Return the raw turns around an anchor (tool calls, outputs, thinking)."""
    return [asdict(t) for t in _r().expand_around(
        session_id, uuid, before, after, source=source)]


@mcp.tool()
def step(session_id: str, uuid: str, direction: str, count: int = 1,
         source: str | None = None) -> list[dict]:
    """Walk to an adjacent turn ('next' or 'prev')."""
    return [asdict(t) for t in _r().step(
        session_id, uuid, direction, count, source=source)]


@mcp.tool()
def grep(pattern: str, session_id: str | None = None, scope_cwd: str | None = None,
         source: str | None = None, limit: int = 100,
         start_date: str | None = None, end_date: str | None = None,
         timezone: str | None = None, on_date: str | None = None,
         project: str | None = None) -> list[dict]:
    """On-demand substring scan over raw session transcripts.

    scope_cwd: pass your current working directory to restrict the scan to the
    current project/repo; omit for a global scan.
    project: a repo/project name (e.g. "payments"). Matches sessions that
    actually worked on that repo — by their tool calls, wherever they were
    launched — plus sessions launched in a folder of that name.
    source: optionally restrict to "claude", "codex", "cursor", or "antigravity".
    limit: maximum number of matches returned (default 100).
    start_date/end_date: inclusive local calendar dates (YYYY-MM-DD).
    on_date: shorthand for one local calendar day; cannot be combined with a range.
    timezone: IANA timezone override; omit it to use the user's computer timezone.
    """
    start_ts, end_ts = date_range_to_epoch(
        start_date, end_date, timezone, on_date=on_date)
    return [_adict(a) for a in _r().grep(
        pattern, session_id, scope_cwd=scope_cwd, source=source, limit=limit,
        start_ts=start_ts, end_ts=end_ts, project=project)]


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
    return _r().recent_sessions(
        scope_cwd=scope_cwd, limit=limit, source=source,
        start_ts=start_ts, end_ts=end_ts, project=project)


@mcp.tool()
def explore(question: str, scope_cwd: str | None = None,
            project: str | None = None, source: str | None = None) -> dict:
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
    """
    from . import explore as explorer
    recall = _guest_hub() or _r()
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
    except explorer.ExploreError as failure:
        return {"error": str(failure)}


def main():
    mcp.run()


if __name__ == "__main__":
    main()
