"""Local MCP server and CLI readers must never open the index read-write.

On the team hub, a long-lived read-write connection in the HTTP reader racing
with the indexer caused sqlite-vec shadow-table failures ("could not write to
vector blob"), silently dropping 63 transcripts. The local MCP server had the
same shape: one read-write Store kept open for the lifetime of the agent
session alongside `session-recall index`.

WHY: docs/decisions/2026-12-12-local-mcp-read-only.md
"""

import json
import shutil
import threading
from pathlib import Path

import pytest

from session_recall import cli, config, server
from session_recall.embed import FakeEmbedder
from session_recall.hub import client as hub_client
from session_recall.index import index_corpus
from session_recall.models import Chunk
from session_recall.rerank import FakeReranker
from session_recall.store import Store, sqlite3 as sr_sqlite3


def _write_claude_session(projects_dir: Path, project_dir: str, filename: str,
                          session_id: str, uuid_prefix: str, user_text: str,
                          assistant_text: str, ts: str = "2026-06-05T10:00:00Z") -> Path:
    d = projects_dir / project_dir
    d.mkdir(parents=True, exist_ok=True)
    path = d / filename
    lines = [
        {
            "type": "user",
            "uuid": f"{uuid_prefix}-u1",
            "sessionId": session_id,
            "cwd": "/Users/me/proj",
            "gitBranch": "main",
            "timestamp": ts,
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "assistant",
            "uuid": f"{uuid_prefix}-a1",
            "sessionId": session_id,
            "cwd": "/Users/me/proj",
            "gitBranch": "main",
            "timestamp": ts,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": assistant_text}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(row) for row in lines) + "\n")
    return path


def _configure_local_server(monkeypatch, db_path: Path, data_dir: Path):
    monkeypatch.setattr(hub_client, "CONFIG_PATH", data_dir / "no-hub.json")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(server, "DB_PATH", db_path)
    monkeypatch.setattr(server, "_recall", None)
    if hasattr(server, "_recall_handle"):
        monkeypatch.setattr(server, "_recall_handle", None)
    monkeypatch.setattr(server, "make_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(server, "make_reranker", lambda: FakeReranker())


def _cleanup_server_recall():
    r = getattr(server, "_recall", None)
    store = getattr(r, "store", None)
    if store is not None:
        try:
            store.close()
        except Exception:
            pass
    server._recall = None
    if hasattr(server, "_recall_handle"):
        server._recall_handle = None


def test_local_mcp_server_cannot_write_and_sees_indexer_updates(tmp_path, monkeypatch):
    """Core invariant: the MCP server's connection MUST refuse all writes, while
    a separate indexer connection writes both vectors and text and the already-
    open MCP server immediately sees the new records across every tool."""
    projects = tmp_path / "projects"
    proj = projects / "-Users-me-proj"
    proj.mkdir(parents=True)
    shutil.copy("tests/fixtures/session_a.jsonl", proj / "session_a.jsonl")

    db_path = tmp_path / "index.db"
    writer = Store(db_path)
    assert writer.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    assert index_corpus(writer, FakeEmbedder(), projects) > 0
    writer.close()

    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    try:
        # Warm the long-lived MCP server connection with initial calls.
        initial = server.recall_search("cache embeddings", k=5)
        assert initial["degraded"] is None
        assert initial["anchors"] and initial["anchors"][0]["session_id"] == "sa"
        assert [s["session_id"] for s in server.recent_sessions()] == ["sa"]

        # Invariant: the MCP server's Store connection MUST reject writes.
        mcp_store = server._r().store
        rogue = Chunk(
            session_id="rogue", uuid="ru1", role="user", text="should fail",
            project="p", cwd="/Users/me/proj", git_branch="main", ts=1785000000,
            file_path="/rogue.jsonl", byte_offset=0, byte_len=10,
            turn_index=0, content_hash="roguehash", source="claude",
        )
        with pytest.raises(sr_sqlite3.OperationalError):
            mcp_store.add(rogue, [0.01] * config.EMBED_DIM)
        with pytest.raises(sr_sqlite3.OperationalError):
            mcp_store.set_meta("tamper", "1")

        # While the MCP server stays open, run a real indexer pass adding a new
        # transcript with distinct text and vectors.
        _write_claude_session(
            projects, "-Users-me-proj", "session_b.jsonl",
            session_id="sb", uuid_prefix="sb",
            user_text="zirconium telemetry migration plan",
            assistant_text="We moved zirconium telemetry to WAL read-only readers.",
            ts="2026-06-05T12:00:00Z",
        )
        indexer = Store(db_path)
        added = index_corpus(indexer, FakeEmbedder(), projects)
        assert added > 0
        # Verify both chunks and vec_chunks landed cleanly.
        vec_count = indexer.db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
        chunk_count = indexer.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        assert vec_count == chunk_count and vec_count >= 4
        indexer.close()

        # The ALREADY-OPEN MCP server must see the new session across every tool.
        hits = server.recall_search("zirconium telemetry", k=5)
        assert hits["degraded"] is None
        assert any(a["session_id"] == "sb" for a in hits["anchors"])
        assert "sb" in [s["session_id"] for s in server.recent_sessions()]
        grep_hits = server.grep("zirconium telemetry", limit=5)
        assert grep_hits["degraded"] is None
        assert any(a["session_id"] == "sb" for a in grep_hits["anchors"])
        expanded = server.expand_around("sb", "sb-u1", before=0, after=1)
        assert len(expanded) == 2
        stepped = server.step("sb", "sb-u1", "next", count=1)
        assert len(stepped) == 1 and "zirconium" in stepped[0]["content"]

        # Explore tool also runs read-only against the same open server recall.
        from session_recall import explore as explorer
        calls = [
            {"content": "", "tool_calls": [
                {"id": "c1", "function": {
                    "name": "search",
                    "arguments": json.dumps({"query": "zirconium telemetry"}),
                }}
            ]},
            {"content": "Zirconium telemetry moved to WAL read-only readers [#1]."},
        ]
        monkeypatch.setattr(explorer.ChatLLM, "from_env", classmethod(lambda cls: lambda msgs, tools: calls.pop(0)))
        exp = server.explore("what happened to zirconium telemetry?")
        assert "error" not in exp
        assert exp["evidence"] and exp["evidence"][0]["session_id"] == "sb"
    finally:
        _cleanup_server_recall()


def test_indexer_writes_concurrently_while_mcp_searches(tmp_path, monkeypatch):
    """Real interaction: background indexer writes multiple transcripts while
    the MCP server runs searches against the same DB."""
    projects = tmp_path / "projects"
    _write_claude_session(
        projects, "-Users-me-proj", "seed.jsonl",
        session_id="seed", uuid_prefix="seed",
        user_text="seed baseline question",
        assistant_text="seed baseline answer",
    )
    db_path = tmp_path / "concurrent.db"
    init = Store(db_path)
    index_corpus(init, FakeEmbedder(), projects)
    init.close()

    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    try:
        # Open the server connection first.
        assert server.recall_search("seed baseline", k=3)["anchors"]

        writer_errors: list[BaseException] = []
        done = threading.Event()

        def run_indexer():
            try:
                for i in range(6):
                    _write_claude_session(
                        projects, "-Users-me-proj", f"batch_{i}.jsonl",
                        session_id=f"batch-{i}", uuid_prefix=f"b{i}",
                        user_text=f"concurrent topic marker_{i}",
                        assistant_text=f"concurrent answer payload_{i}",
                        ts=f"2026-06-05T12:0{i}:00Z",
                    )
                    idx = Store(db_path)
                    try:
                        index_corpus(idx, FakeEmbedder(), projects)
                    finally:
                        idx.close()
            except BaseException as exc:  # noqa: BLE001
                writer_errors.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=run_indexer)
        t.start()
        reader_calls = 0
        while not done.is_set():
            res = server.recall_search("concurrent topic", k=5)
            assert res["degraded"] is None
            server.recent_sessions(limit=5)
            reader_calls += 1
        t.join()

        assert writer_errors == [], f"indexer failed: {writer_errors}"
        assert reader_calls >= 1
        # Every batch session's chunks and vectors are present and visible to MCP.
        sessions = {s["session_id"] for s in server.recent_sessions(limit=20)}
        for i in range(6):
            assert f"batch-{i}" in sessions
        check = Store(db_path, read_only=True)
        chunks_n = check.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        vecs_n = check.db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
        check.close()
        assert chunks_n == vecs_n and chunks_n >= 14
    finally:
        _cleanup_server_recall()


def test_mcp_server_when_db_does_not_exist_yet_and_appears_later(tmp_path, monkeypatch):
    """First launch before the first `session-recall index`: the server must not
    crash and must not create the DB file (which would race with the indexer).
    Once the indexer creates the DB, the next call sees it with no restart."""
    missing_dir = tmp_path / "not-created-yet"
    db_path = missing_dir / "index.db"
    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    try:
        res = server.recall_search("anything", k=5)
        assert res["anchors"] == []
        assert res["degraded"] and "session-recall index" in res["degraded"]
        assert "notice" in res
        assert "embedder or reranker" not in res["notice"]
        assert server.recent_sessions() == []
        grep_empty = server.grep("anything")
        assert grep_empty["anchors"] == []
        assert grep_empty["degraded"] and "session-recall index" in grep_empty["degraded"]
        assert "notice" in grep_empty
        assert server.expand_around("s1", "u1") == []
        assert server.step("s1", "u1", "next") == []
        with pytest.raises(ValueError):
            server.step("s1", "u1", "sideways")
        assert not db_path.exists(), "MCP server must never create index.db"
        assert not missing_dir.exists(), "MCP server must not create parent dirs"

        # Now the indexer creates the DB for the first time.
        projects = tmp_path / "projects"
        _write_claude_session(
            projects, "-Users-me-proj", "first.jsonl",
            session_id="first", uuid_prefix="f",
            user_text="first indexed question",
            assistant_text="first indexed answer",
        )
        writer = Store(db_path)
        index_corpus(writer, FakeEmbedder(), projects)
        writer.close()

        # Without restarting the server, the next tool call sees the new index.
        found = server.recall_search("first indexed", k=5)
        assert found["degraded"] is None
        assert any(a["session_id"] == "first" for a in found["anchors"])
        assert [s["session_id"] for s in server.recent_sessions()] == ["first"]
    finally:
        _cleanup_server_recall()


def test_mcp_server_with_empty_initialized_db(tmp_path, monkeypatch):
    """An initialized DB with zero chunks works cleanly in read-only mode."""
    db_path = tmp_path / "empty.db"
    Store(db_path).close()
    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    try:
        res = server.recall_search("anything", k=5)
        assert res == {"anchors": [], "degraded": None}
        assert server.recent_sessions() == []
        assert server.grep("anything") == {"anchors": [], "degraded": None}
        assert server._r().store.read_only is True
    finally:
        _cleanup_server_recall()


def test_read_only_store_and_mcp_reject_old_or_empty_file_schema_clearly(tmp_path, monkeypatch):
    """An older-schema DB (pre-v0.3 without `source`, or pre-registrar without
    `session_repos`) or a 0-byte file must fail with a clear actionable error
    telling the user to run `session-recall index`, not a mid-query sqlite crash."""
    from session_recall.store import SchemaOutdatedError

    # 1. Legacy v0.2 DB (no `source`, no `meta`, no `session_repos`/`session_info`)
    legacy_db = tmp_path / "legacy.db"
    raw = sr_sqlite3.connect(str(legacy_db))
    raw.execute(
        "CREATE TABLE chunks(id INTEGER PRIMARY KEY, session_id TEXT, uuid TEXT, "
        "role TEXT, text TEXT, project TEXT, cwd TEXT, git_branch TEXT, ts INTEGER, "
        "file_path TEXT, byte_offset INTEGER, byte_len INTEGER, turn_index INTEGER, "
        "content_hash TEXT)"
    )
    raw.execute("CREATE TABLE indexed_files(path TEXT PRIMARY KEY, sig TEXT)")
    raw.commit()
    raw.close()

    _configure_local_server(monkeypatch, legacy_db, tmp_path / "data")
    try:
        with pytest.raises(SchemaOutdatedError) as exc:
            server.recall_search("anything")
        assert "session-recall index" in str(exc.value)
        assert server._recall is None, "failed open must not cache a broken recall"

        # explore returns {"error": ...} instead of raising
        out = server.explore("anything?")
        assert "error" in out and "session-recall index" in out["error"]

        # Once the indexer migrates the DB, the next MCP call succeeds immediately.
        Store(legacy_db).close()
        ok = server.recall_search("anything")
        assert ok == {"anchors": [], "degraded": None}
    finally:
        _cleanup_server_recall()

    # 2. Pre-registrar DB: has chunks+vec+fts+indexed_files+meta, missing session_repos
    partial_db = tmp_path / "partial.db"
    Store(partial_db).close()
    raw = sr_sqlite3.connect(str(partial_db))
    raw.execute("DROP TABLE session_repos")
    raw.commit()
    raw.close()
    with pytest.raises(SchemaOutdatedError, match="session_repos"):
        Store(partial_db, read_only=True)

    # 3. 0-byte empty file
    zero_db = tmp_path / "zero.db"
    zero_db.touch()
    with pytest.raises(SchemaOutdatedError, match="session-recall index"):
        Store(zero_db, read_only=True)


def test_mcp_server_reports_clean_error_when_locked_past_busy_timeout(tmp_path, monkeypatch):
    """In DELETE journal mode, if a writer holds BEGIN EXCLUSIVE longer than
    busy_timeout, MCP must fail cleanly with IndexBusyError (not hang) and
    recover immediately once the lock is released."""
    from session_recall.store import IndexBusyError

    projects = tmp_path / "projects"
    _write_claude_session(
        projects, "-Users-me-proj", "s.jsonl",
        session_id="s1", uuid_prefix="u",
        user_text="lock test question",
        assistant_text="lock test answer",
    )
    db_path = tmp_path / "locked.db"
    w = Store(db_path)
    assert w.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    index_corpus(w, FakeEmbedder(), projects)
    w.close()

    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    monkeypatch.setattr(server, "BUSY_TIMEOUT_MS", 100)

    locker = sr_sqlite3.connect(str(db_path), isolation_level=None)
    try:
        # Case A: lock held during first open.
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(IndexBusyError, match="locked"):
            server.recall_search("lock test")
        assert server._recall is None
        locker.execute("ROLLBACK")

        # Now open succeeds.
        assert server.recall_search("lock test")["anchors"]

        # Case B: lock held after the server connection is already open.
        locker.execute("BEGIN EXCLUSIVE")
        with pytest.raises(IndexBusyError, match="locked"):
            server.recall_search("lock test")
        with pytest.raises(IndexBusyError, match="locked"):
            server.recent_sessions()
        locker.execute("ROLLBACK")

        # Immediately recovers once lock is released.
        assert server.recall_search("lock test")["anchors"]
    finally:
        try:
            locker.execute("ROLLBACK")
        except Exception:
            pass
        locker.close()
        _cleanup_server_recall()


def test_mcp_server_handles_db_deleted_and_rebuilt_after_open(tmp_path, monkeypatch):
    """If index.db is deleted after the MCP server opened it, the server must
    not crash or keep serving phantom rows from the unlinked inode; once the
    indexer rebuilds index.db, the server must reopen it and see the new data."""
    projects = tmp_path / "projects"
    _write_claude_session(
        projects, "-Users-me-proj", "a.jsonl",
        session_id="old-session", uuid_prefix="old",
        user_text="alpha obsolete question",
        assistant_text="alpha obsolete answer",
    )
    db_path = tmp_path / "rebuilt.db"
    w = Store(db_path)
    index_corpus(w, FakeEmbedder(), projects)
    w.close()

    _configure_local_server(monkeypatch, db_path, tmp_path / "data")
    try:
        assert any(a["session_id"] == "old-session"
                   for a in server.recall_search("alpha obsolete")["anchors"])

        # Delete the DB file (and WAL sidecars if present) while MCP stays open.
        for suffix in ("", "-wal", "-shm"):
            p = db_path.with_name(db_path.name + suffix)
            if p.exists():
                p.unlink()

        gone = server.recall_search("alpha obsolete")
        assert gone["anchors"] == [], "must not serve phantom rows from unlinked inode"
        assert gone["degraded"] and "session-recall index" in gone["degraded"]
        assert server.recent_sessions() == []
        assert not db_path.exists()

        # Rebuild index.db at the same path with completely different history.
        shutil.rmtree(projects)
        _write_claude_session(
            projects, "-Users-me-proj", "b.jsonl",
            session_id="fresh-session", uuid_prefix="new",
            user_text="bravo rebuilt question",
            assistant_text="bravo rebuilt answer",
        )
        w2 = Store(db_path)
        index_corpus(w2, FakeEmbedder(), projects)
        w2.close()

        rebuilt = server.recall_search("bravo rebuilt")
        assert rebuilt["degraded"] is None
        assert rebuilt["anchors"]
        assert {a["session_id"] for a in rebuilt["anchors"]} == {"fresh-session"}
        assert [s["session_id"] for s in server.recent_sessions()] == ["fresh-session"]

        # Atomic replacement (new inode without an intermediate missing window).
        alt_db = tmp_path / "alt.db"
        shutil.rmtree(projects)
        _write_claude_session(
            projects, "-Users-me-proj", "c.jsonl",
            session_id="atomic-session", uuid_prefix="atom",
            user_text="charlie atomic question",
            assistant_text="charlie atomic answer",
        )
        w3 = Store(alt_db)
        index_corpus(w3, FakeEmbedder(), projects)
        w3.close()
        alt_db.replace(db_path)

        replaced = server.recall_search("charlie atomic")
        assert replaced["degraded"] is None
        assert {a["session_id"] for a in replaced["anchors"]} == {"atomic-session"}
    finally:
        _cleanup_server_recall()


def test_cli_read_commands_are_read_only_and_never_create_db(tmp_path, monkeypatch, capsys):
    """CLI read commands (`search`, `recent`, `grep`, `health`) open read-only,
    do not create a missing DB, and report missing/outdated DB without a stack."""
    db_path = tmp_path / "cli-ro.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "CLAUDE_PROJECTS", tmp_path / "no-claude")
    monkeypatch.setattr(config, "CODEX_SESSIONS", tmp_path / "no-codex")
    monkeypatch.setattr(config, "CODEX_ARCHIVED_SESSIONS", tmp_path / "no-codex-arch")
    monkeypatch.setattr(config, "CURSOR_DB", tmp_path / "no-cursor")
    monkeypatch.setattr(cli, "make_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr(cli, "make_reranker", lambda: None)

    for argv in (["search", "hello"], ["recent"], ["grep", "hello"], ["health"]):
        rc = cli.main(argv)
        err = capsys.readouterr().err
        assert rc == 1
        assert "session-recall index" in err
        assert not db_path.exists(), f"CLI {argv[0]} must not create missing DB"

    # Now create a real index and confirm read commands pass read_only=True.
    projects = tmp_path / "projects"
    _write_claude_session(
        projects, "-Users-me-proj", "s.jsonl",
        session_id="s-cli", uuid_prefix="c",
        user_text="cli readonly probe",
        assistant_text="cli readonly response",
    )
    monkeypatch.setattr(config, "CLAUDE_PROJECTS", projects)
    assert cli.main(["index"]) == 0
    capsys.readouterr()

    seen_flags: list[tuple[str, bool]] = []
    real_store = Store

    def spy_store(path, read_only=False, *a, **kw):
        seen_flags.append((str(path), read_only))
        return real_store(path, read_only=read_only, *a, **kw)

    monkeypatch.setattr(cli, "Store", spy_store)
    assert cli.main(["search", "cli readonly"]) == 0
    assert cli.main(["recent"]) == 0
    assert cli.main(["grep", "cli readonly"]) == 0
    cli.main(["health"])
    assert [ro for _, ro in seen_flags] == [True, True, True, True]

    # Prune stays read-write.
    seen_flags.clear()
    assert cli.main(["prune"]) == 0
    assert seen_flags == [(str(db_path), False)]

    # Outdated schema on read commands: clean error, exit code 1, no stack trace.
    monkeypatch.setattr(cli, "Store", real_store)
    outdated_db = tmp_path / "outdated-cli.db"
    Store(outdated_db).close()
    raw = sr_sqlite3.connect(str(outdated_db))
    raw.execute("DROP TABLE session_repos")
    raw.commit()
    raw.close()
    monkeypatch.setattr(config, "DB_PATH", outdated_db)
    for argv in (["search", "hello"], ["recent"], ["grep", "hello"], ["health"]):
        rc = cli.main(argv)
        err = capsys.readouterr().err
        assert rc == 1
        assert "session_repos" in err and "session-recall index" in err


def test_share_serve_and_notify_open_store_read_only(tmp_path, monkeypatch, capsys):
    """Long-running share loops (`share serve`, `share notify`) only search the
    index and must open it read-only."""
    from session_recall.share import cli as share_cli, identity as id_mod, telegram as tg_mod
    from session_recall.share.transport import InMemoryTransport

    data_dir = tmp_path / "data"
    sdir = data_dir / "share"
    id_mod.create(sdir, "maxim")
    tg_mod.save_config(sdir, tg_mod.TgConfig(token="tok", chat_id=123))

    db_path = tmp_path / "share-index.db"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(share_cli, "from_env", lambda env, identity=None: InMemoryTransport())

    # Missing DB: clean error, no DB created.
    assert cli.main(["share", "serve", "--once"]) == 1
    assert "session-recall index" in capsys.readouterr().err
    assert not db_path.exists()

    assert cli.main(["share", "notify", "--once"]) == 1
    assert "session-recall index" in capsys.readouterr().err
    assert not db_path.exists()

    # With a real DB: both open Store(read_only=True).
    Store(db_path).close()
    seen: list[bool] = []
    real_store = Store

    def spy_store(path, read_only=False, *a, **kw):
        seen.append(read_only)
        return real_store(path, read_only=read_only, *a, **kw)

    import session_recall.store as store_mod
    monkeypatch.setattr(store_mod, "Store", spy_store)
    monkeypatch.setattr("session_recall.embed.make_embedder", lambda: FakeEmbedder())
    monkeypatch.setattr("session_recall.rerank.make_reranker", lambda: None)
    monkeypatch.setattr("session_recall.share.compose.make_composer", lambda: None)

    assert cli.main(["share", "serve", "--once"]) == 0
    assert seen == [True]

    monkeypatch.setattr(tg_mod.TgApi, "get_updates", lambda self, offset=0, timeout=0: [])
    seen.clear()
    assert cli.main(["share", "notify", "--once"]) == 0
    assert seen == [True]


def test_hub_mode_build_recall_stays_remote_and_untouched(tmp_path, monkeypatch):
    """When joined to a team hub as a member, build_recall() still returns
    RemoteRecall without touching the local DB_PATH."""
    from session_recall.hub.remote import RemoteRecall

    hub_path = tmp_path / "hub.json"
    hub_client.HubConfig("http://127.0.0.1:9999", "sr_k", 1, "member").save(hub_path)
    monkeypatch.setattr(hub_client, "CONFIG_PATH", hub_path)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "never-touched.db")
    monkeypatch.setattr(server, "_recall", None)
    if hasattr(server, "_recall_handle"):
        monkeypatch.setattr(server, "_recall_handle", None)

    built = server.build_recall()
    assert isinstance(built, RemoteRecall)
    assert not (tmp_path / "never-touched.db").exists()


def test_cli_index_crash_mid_file_does_not_commit_partial_chunks(tmp_path, monkeypatch):
    """If `session-recall index` aborts mid-file (after inserting some chunks
    but before its per-file commit), cli.py must NOT commit the half-written
    transaction on exit; a subsequent `index` must cleanly index the file."""
    projects = tmp_path / "projects"
    _write_claude_session(
        projects, "-Users-me-proj", "two_turns.jsonl",
        session_id="s-half", uuid_prefix="h",
        user_text="first chunk before crash",
        assistant_text="second chunk triggers crash",
    )
    db_path = tmp_path / "crash.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "CLAUDE_PROJECTS", projects)
    monkeypatch.setattr(config, "CODEX_SESSIONS", tmp_path / "no-codex")
    monkeypatch.setattr(config, "CODEX_ARCHIVED_SESSIONS", tmp_path / "no-codex-arch")
    monkeypatch.setattr(config, "CURSOR_DB", tmp_path / "no-cursor")
    monkeypatch.setattr(cli, "make_embedder", lambda: FakeEmbedder())

    real_add = Store.add
    calls = {"n": 0}

    def crash_on_second_chunk(self, chunk, embedding):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt("simulated abort mid-file")
        return real_add(self, chunk, embedding)

    monkeypatch.setattr(Store, "add", crash_on_second_chunk)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["index"])

    # Nothing from the aborted file may be committed to disk.
    inspect_store = Store(db_path, read_only=True)
    try:
        assert inspect_store.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        assert inspect_store.db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0] == 0
        assert inspect_store.db.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0] == 0
    finally:
        inspect_store.close()

    # Re-running `index` cleanly indexes the entire file.
    monkeypatch.setattr(Store, "add", real_add)
    assert cli.main(["index"]) == 0
    check = Store(db_path, read_only=True)
    try:
        assert check.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 2
        assert check.db.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0] == 2
        assert check.db.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0] == 1
    finally:
        check.close()


def test_read_only_store_escapes_percent_question_and_hash_in_uri(tmp_path):
    """`%` must be escaped before `?` and `#` in SQLite URIs, otherwise a path
    containing `%20` decodes to a space and opens the wrong file."""
    decoy = tmp_path / "dir with space" / "index.db"
    target = tmp_path / "dir%20with?special#chars" / "index.db"

    w_decoy = Store(decoy)
    w_decoy.set_meta("which", "decoy")
    w_decoy.commit()
    w_decoy.close()

    w_target = Store(target)
    w_target.set_meta("which", "target")
    w_target.commit()
    w_target.close()

    ro = Store(target, read_only=True)
    try:
        assert ro.get_meta("which") == "target"
    finally:
        ro.close()

