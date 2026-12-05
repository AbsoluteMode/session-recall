"""Antigravity through the team hub: a member's conversations travel, the
hub indexes them with the workspace and subagent facts the member's app store
holds, and a log the app rewrote converges instead of growing a stale prefix.

Runs the real hub on an ephemeral port and the real indexer, because the
point is that the two halves agree on a layout neither side has on its own."""

import json
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from session_recall.embed import FakeEmbedder
from session_recall.hub import storage
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.client import join, local_files, push
from session_recall.hub.indexer import index_all
from session_recall.store import Store

MAIN = "12345678-1234-4234-8234-123456789abc"
WORKER = "22345678-1234-4234-8234-123456789abc"      # a subagent conversation
CLI = "32345678-1234-4234-8234-123456789abc"
FAKE_KEY = "sk-ant-api03-" + "Q" * 40


def _user(i, text):
    return {"step_index": i, "source": "USER_EXPLICIT", "type": "USER_INPUT",
            "created_at": "2026-12-05T10:00:00Z",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"}


def _reply(i, text):
    return {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-05T10:00:05Z", "content": text}


def _write(app_dir: Path, conv_id: str, rows, name="transcript_full.jsonl") -> Path:
    logs = app_dir / "brain" / conv_id / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    return path


def _db(app_dir: Path, rows) -> None:
    app_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, "
                 "workspace_uris TEXT, agent_name TEXT, parent_conversation_id TEXT, "
                 "nesting_depth INTEGER)")
    conn.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


@pytest.fixture
def gemini(tmp_path):
    """Two app surfaces, one with a subagent, as ~/.gemini lays them out."""
    home = tmp_path / ".gemini"
    ide, cli = home / "antigravity", home / "antigravity-cli"
    _db(ide, [(MAIN, json.dumps(["file:///Users/egor/work/payments"]), "", "", 0),
              (WORKER, "[]", "researcher", MAIN, 1)])
    _write(ide, MAIN, [
        _user(0, "почему падает оплата"),
        {"step_index": 1, "source": "MODEL", "type": "GENERIC",
         "created_at": "2026-12-05T10:00:03Z", "content": f"ANTHROPIC_API_KEY={FAKE_KEY}"},
        _reply(2, "Таймаут шлюза, подняли до 30 секунд.")])
    _write(ide, MAIN, [_user(0, "старая сжатая копия")], name="transcript.jsonl")
    _write(ide, WORKER, [_user(0, "задача субагента"), _reply(1, "сделано")])
    _db(cli, [(CLI, json.dumps(["file:///Users/egor/work/infra"]), "", "", 0)])
    _write(cli, CLI, [_user(0, "перезапусти воркер"), _reply(1, "Перезапущен.")])
    return (ide, cli, home / "antigravity-ide")


@pytest.fixture
def roots(tmp_path, gemini):
    return {"claude_root": tmp_path / "none-claude",
            "codex_sessions": tmp_path / "none-codex",
            "codex_archive": tmp_path / "none-archive",
            "antigravity_dirs": gemini,
            "outbox": tmp_path / "outbox"}


@pytest.fixture
def hub(tmp_path):
    return Hub(tmp_path / "hub", recall_factory=lambda: None)


@pytest.fixture
def cfg(hub, tmp_path):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield join(url, hub.keys.issue("egor"), path=tmp_path / "hub.json")
    httpd.shutdown()
    httpd.server_close()


def test_local_files_ships_one_transcript_per_conversation_and_the_summaries(roots):
    rels = sorted(rel for rel, _ in local_files(**roots))
    assert rels == [
        f"antigravity/antigravity-cli/brain/{CLI}/logs/transcript_full.jsonl",
        "antigravity/antigravity-cli/conversation_summaries.jsonl",
        f"antigravity/antigravity/brain/{MAIN}/logs/transcript_full.jsonl",
        "antigravity/antigravity/conversation_summaries.jsonl",
    ]
    # The compact copy and the subagent stay home; every path passes the
    # hub's ingest boundary, which refuses the on-disk `.system_generated`.
    assert all(storage.is_safe_rel(rel) for rel in rels)
    assert not storage.is_safe_rel(
        f"antigravity/antigravity/brain/{MAIN}/.system_generated/logs/transcript.jsonl")


def test_hub_indexes_a_members_antigravity_with_their_workspace(cfg, hub, roots):
    stats = push(cfg, roots=roots)
    assert stats["failed"] == 0 and stats["files"] == 4
    assert stats["redacted"] == 1          # the key in tool output never left

    counts = index_all(hub, embedder=FakeEmbedder())
    assert counts == {"egor": 4}

    store = Store(hub.db_path, read_only=True)
    rows = store.db.execute(
        "SELECT source, project, role, text FROM chunks ORDER BY project, id").fetchall()
    store.close()
    assert rows == [
        ("antigravity", "infra", "user", "перезапусти воркер"),
        ("antigravity", "infra", "assistant", "Перезапущен."),
        ("antigravity", "payments", "user", "почему падает оплата"),
        ("antigravity", "payments", "assistant", "Таймаут шлюза, подняли до 30 секунд."),
    ]
    stored = storage.resolve(
        hub.transcripts, "egor",
        f"antigravity/antigravity/brain/{MAIN}/logs/transcript_full.jsonl").read_text()
    assert FAKE_KEY not in stored


def test_a_rewritten_log_is_replaced_not_extended(cfg, hub, roots, gemini):
    """Antigravity rewrites its logs. Sending only the bytes past the old
    length would leave the hub with the old prefix and a new tail."""
    push(cfg, roots=roots)
    _write(gemini[1], CLI, [_user(0, "другой первый вопрос подлиннее"),
                            _reply(1, "Перезапущен."), _reply(2, "И проверен.")])
    local = (gemini[1] / "brain" / CLI / ".system_generated" / "logs"
             / "transcript_full.jsonl")

    stats = push(cfg, roots=roots)
    assert stats["files"] == 1
    stored = storage.resolve(
        hub.transcripts, "egor",
        f"antigravity/antigravity-cli/brain/{CLI}/logs/transcript_full.jsonl")
    assert stored.read_bytes() == local.read_bytes()
    assert push(cfg, roots=roots)["files"] == 0     # converged: nothing left


def test_unchanged_summaries_are_not_resent(cfg, hub, roots, gemini):
    push(cfg, roots=roots)
    assert push(cfg, roots=roots)["files"] == 0
    _db(gemini[0] / "extra", [])    # unrelated churn elsewhere changes nothing
    assert push(cfg, roots=roots)["files"] == 0


def test_hub_without_the_sidecar_still_indexes_by_reading_the_transcript(
        cfg, hub, roots):
    """An older client sends transcripts only. The indexer then falls back to
    the transcript itself, as it does locally when the app store is missing."""
    push(cfg, roots=roots)
    for owner_dir in (hub.transcripts / "egor" / "antigravity").iterdir():
        (owner_dir / "conversation_summaries.jsonl").unlink()
    counts = index_all(hub, embedder=FakeEmbedder())
    assert counts == {"egor": 4}
