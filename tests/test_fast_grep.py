"""Fast grep: soundness (oracle equivalence), freshest-first order, HTTP hub
timeout degradation, and adversarial edge cases.

WHY: docs/decisions/2026-12-14-fast-grep.md
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import session_recall.cli as cli
import session_recall.config as sr_config
import session_recall.server as server
from session_recall.embed import FakeEmbedder
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.client import HubConfig
from session_recall.hub.indexer import index_all
from session_recall.hub.remote import RemoteRecall
from session_recall.index import index_corpus
from session_recall.models import Anchor, Chunk
from session_recall.retrieve import Recall, _match_snippet
from session_recall.scope import in_scope, project_label, repo_root
from session_recall.store import Store
from session_recall.transcripts import iter_transcript_events, sanitize_raw


# ---------------------------------------------------------------------------
# Reference oracle: the previous Recall.grep implementation verbatim (with no
# byte prefilter and no time budget), used to prove zero false negatives and
# zero false positives on random and adversarial patterns.
# ---------------------------------------------------------------------------

def _legacy_grep(
    recall: Recall,
    pattern: str,
    session_id: str | None = None,
    scope_cwd: str | None = None,
    source: str | None = None,
    limit: int = 10_000,
    start_ts: int | None = None,
    end_ts: int | None = None,
    project: str | None = None,
) -> list[Anchor]:
    if limit < 1 or not pattern:
        return []
    root = repo_root(scope_cwd) if scope_cwd else None
    touched_root = recall.store.sessions_touching(root=root) if root else set()
    touched_project = recall.store.sessions_touching(repo=project) if project else set()
    meta: dict[str, list[tuple[str, str, str, str]]] = {}
    for sid, path, chunk_project, cwd, chunk_source in recall.store.db.execute(
        "SELECT DISTINCT session_id, file_path, project, cwd, source FROM chunks"
    ).fetchall():
        meta.setdefault(path, []).append((sid, chunk_project, cwd, chunk_source))
    indexed = recall.store.db.execute("SELECT path, source FROM indexed_files").fetchall()
    paths = [(p, s or "claude") for p, s in indexed if not source or s == source]
    known = {p for p, _ in paths}
    paths += [
        (p, rows[0][3])
        for p, rows in meta.items()
        if p not in known and (not source or rows[0][3] == source)
    ]
    hits: list[Anchor] = []
    for path, path_source in paths:
        rows = meta.get(path)
        if rows:
            if (
                path_source in ("codex", "antigravity")
                and session_id
                and not any(s == session_id for s, _, _, _ in rows)
            ):
                continue
        try:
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
                        continue
                label = None
                if project and t_key not in touched_project:
                    label = project_label(t_cwd) if t_cwd else (rows[0][1] if rows else "")
                    if label.lower() != project.lower():
                        continue
                blob = json.dumps(sanitize_raw(event.obj), ensure_ascii=False)
                if pattern in blob:
                    if label is None:
                        label = project_label(t_cwd) if t_cwd else (rows[0][1] if rows else "")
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
                        return recall._with_repos(hits)
        except OSError:
            continue
    return recall._with_repos(hits)


def _anchor_key(a: Anchor) -> tuple:
    return (
        a.source, a.session_id, a.uuid, a.role,
        a.snippet, a.project, a.when, tuple(a.repos or ()),
    )


def _build_adversarial_corpus(tmp_path: Path) -> tuple[Recall, list[str]]:
    """Small multi-source archive packing every tricky JSON encoding case."""
    claude_dir = tmp_path / "claude" / "-work-alpha"
    claude_dir.mkdir(parents=True)
    codex_dir = tmp_path / "codex" / "2026" / "06" / "10"
    codex_dir.mkdir(parents=True)
    agy_root = tmp_path / "agy"
    agy_sid = "11111111-2222-3333-4444-555555555555"
    agy_logs = agy_root / "brain" / agy_sid / "logs"
    agy_logs.mkdir(parents=True)

    # 1. Claude file with raw hand-crafted JSON escapes:
    #    - ASCII \u0043 escape ("CONSENT_VERSION")
    #    - Lowercase \u04xx Cyrillic ("привет мир")
    #    - Uppercase \u043F Cyrillic ("ПРОВЕРКА")
    #    - Mixed UTF-8 + \u04xx Cyrillic ("смешанный_ключ")
    #    - Surrogate pair emoji \uD83D\uDE00 (uppercase) and \ud83d\ude80 (lowercase)
    #    - Escaped slashes \/ ("https:\/\/example.com\/v1\/grep")
    #    - Control escape \u000a -> \n ("n_after_nl"), \u001B -> \u001b ("1b[31m")
    #    - Scientific notation float 1e3 -> 1000.0
    #    - Sanitized "signature" sitting between keys "a":1 and "b":2
    #    - Regex metacharacters and quotes/backslashes
    #    - Mixed sessionId + tool_result-only turn
    raw_claude_lines = [
        # ASCII \u0043 + escaped slashes + control \u000a + \u001B
        '{"type":"user","uuid":"c1","sessionId":"sc-1","cwd":"/work/alpha",'
        '"timestamp":"2026-06-01T10:00:00Z","message":{"role":"user","content":'
        '"\\u0043ONSENT_VERSION https:\\/\\/example.com\\/v1\\/grep \\u000a_after_nl \\u001B[31mred"}}',
        # Lowercase ensure_ascii=True Cyrillic + uppercase \u043F + mixed UTF-8/\u
        '{"type":"assistant","uuid":"c2","sessionId":"sc-1","cwd":"/work/alpha",'
        '"timestamp":"2026-06-01T10:05:00Z","message":{"role":"assistant","content":'
        '[{"type":"text","text":"\\u043f\\u0440\\u0438\\u0432\\u0435\\u0442 '
        '\\u041F\\u0420\\u041E\\u0412\\u0415\\u0420\\u041A\\u0410 '
        '\\u0441\\u043cе\\u0448анный_ключ \\uD83D\\uDE00 \\ud83d\\ude80"}]}}',
        # Numbers, signature adjacency, quotes, backslashes, regex metachars
        '{"type":"user","uuid":"c3","sessionId":"sc-1","cwd":"/work/alpha",'
        '"timestamp":"2026-06-01T10:10:00Z","a":1,"signature":"SECRET_SIG_NEVER_MATCH",'
        '"b":2,"num":1e3,"flag":true,"message":{"role":"user","content":'
        '"regex a.*b[0]+(c|d)?^$ quote=\\"hi\\" slash=C:\\\\Users\\\\dev"}}',
        # Secondary session in the SAME file, tool_result only (no chunks!)
        '{"type":"user","uuid":"c4","sessionId":"sc-2","cwd":"/work/beta",'
        '"timestamp":"2026-06-02T10:00:00Z","message":{"role":"user","content":'
        '[{"type":"tool_result","content":"TOOL_SECONDARY_ONLY_77"}]}}',
    ]
    c_file = claude_dir / "sc-1.jsonl"
    c_file.write_text("\n".join(raw_claude_lines) + "\n", encoding="utf-8")
    os.utime(c_file, (1780300000, 1780300000))

    # 2. Chunk-less Claude file (pure tool_result / system-reminder)
    c_noise = claude_dir / "sc-noise.jsonl"
    c_noise.write_text(
        '{"type":"user","uuid":"cn1","sessionId":"sc-noise","cwd":"/work/alpha",'
        '"timestamp":"2026-06-03T10:00:00Z","message":{"role":"user","content":'
        '"<system-reminder>CHUNK_LESS_MARKER</system-reminder>"}}\n',
        encoding="utf-8",
    )
    os.utime(c_noise, (1780400000, 1780400000))

    # 3. Codex file with session_meta, turn_context cwd change, encrypted_content
    codex_sid = "22222222-3333-4444-5555-666666666666"
    codex_file = codex_dir / f"rollout-001-{codex_sid}.jsonl"
    codex_rows = [
        {"type": "session_meta", "timestamp": "2026-06-04T10:00:00Z",
         "payload": {"id": codex_sid, "cwd": "/work/alpha", "git": {"branch": "main"}}},
        {"type": "event_msg", "timestamp": "2026-06-04T10:01:00Z",
         "payload": {"type": "user_message", "message": "Codex UTF-8 кириллица и CONSENT_VERSION"}},
        {"type": "turn_context", "timestamp": "2026-06-04T10:02:00Z",
         "payload": {"cwd": "/work/gamma"}},
        {"type": "response_item", "timestamp": "2026-06-04T10:03:00Z",
         "payload": {
             "type": "function_call_output",
             "output": "CODEX_GAMMA_TOOL_OUTPUT",
             "encrypted_content": "ENCRYPTED_NEVER_LEAK",
         }},
    ]
    codex_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in codex_rows) + "\n",
        encoding="utf-8",
    )
    os.utime(codex_file, (1780500000, 1780500000))

    # 4. Antigravity file + sidecar
    agy_file = agy_logs / "transcript_full.jsonl"
    agy_rows = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
         "created_at": "2026-06-05T10:00:00Z",
         "content": "<USER_REQUEST>\nАнтигравити запрос про CONSENT_VERSION\n</USER_REQUEST>"},
        {"step_index": 1, "source": "MODEL", "type": "GENERIC",
         "created_at": "2026-06-05T10:01:00Z",
         "content": "AGY_TOOL_RESULT_999"},
    ]
    agy_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in agy_rows) + "\n",
        encoding="utf-8",
    )
    os.utime(agy_file, (1780600000, 1780600000))
    (agy_root / "conversation_summaries.jsonl").write_text(
        json.dumps({"conversation_id": agy_sid, "cwd": "/work/alpha", "sidechain": False}) + "\n",
        encoding="utf-8",
    )

    store = Store(tmp_path / "prop.db")
    emb = FakeEmbedder()
    index_corpus(
        store, emb,
        tmp_path / "claude",
        codex_dirs=[tmp_path / "codex"],
        antigravity_dirs=[agy_root],
    )

    # Also add one Cursor snapshot file directly to indexed_files + chunks
    cursor_file = tmp_path / "cursor_snap.jsonl"
    cursor_row = {
        "type": "user", "uuid": "cur1", "sessionId": "cursor-s1",
        "cwd": "/work/beta", "timestamp": "2026-06-06T10:00:00Z",
        "message": {"role": "user", "content": "Cursor bubble CONSENT_VERSION привет"},
    }
    cursor_file.write_text(json.dumps(cursor_row, ensure_ascii=False) + "\n", encoding="utf-8")
    store.add(
        Chunk(
            session_id="cursor-s1", uuid="cur1", role="user",
            text="Cursor bubble CONSENT_VERSION привет", project="beta",
            cwd="/work/beta", git_branch="", ts=1780740000,
            file_path=str(cursor_file), byte_offset=0, byte_len=50, turn_index=0,
            content_hash=hashlib.sha256(b"cur1").hexdigest(), source="cursor",
        ),
        emb.embed_documents(["cursor"])[0],
    )
    store.mark_indexed(
        str(cursor_file),
        f"cursor-v2:{sr_config.embed_fingerprint()}:1780740000000:1:deadbeef",
        source="cursor",
    )
    store.commit()

    # Collect all sanitized blobs so the property test can slice random substrings
    blobs: list[str] = []
    for path, src in (
        (c_file, "claude"),
        (c_noise, "claude"),
        (codex_file, "codex"),
        (agy_file, "antigravity"),
        (cursor_file, "cursor"),
    ):
        for ev in iter_transcript_events(path, source=src):
            blobs.append(json.dumps(sanitize_raw(ev.obj), ensure_ascii=False))

    return Recall(store, emb, None), blobs


def test_property_equivalence_against_legacy_oracle(tmp_path):
    """Property test: fast Recall.grep must return the exact same match set as
    the legacy full-parse oracle on adversarial and random patterns + filters."""
    recall, blobs = _build_adversarial_corpus(tmp_path)
    try:
        adversarial_patterns = [
            "CONSENT_VERSION",
            "https://example.com/v1/grep",
            "/v1/grep",
            "n_after_nl",
            r"\n_after_nl",
            "1b[31m",
            "u001b[31m",
            "привет",
            "ПРОВЕРКА",
            "смешанный_ключ",
            "😀",
            "🚀",
            "1000.0",
            '1, "b": 2',
            '"role": "user"',
            '": "',
            " true",
            "true",
            "a.*b[0]+(c|d)?^$",
            r'quote=\"hi\"',
            r"C:\\Users\\dev",
            "SECRET_SIG_NEVER_MATCH",
            "ENCRYPTED_NEVER_LEAK",
            "TOOL_SECONDARY_ONLY_77",
            "CHUNK_LESS_MARKER",
            "CODEX_GAMMA_TOOL_OUTPUT",
            "AGY_TOOL_RESULT_999",
            "Cursor bubble",
            "absent_pattern_xyz",
            " ",
            "a",
            "1",
            "\n",
            "foo\tbar",
        ]

        rng = random.Random(20261214)
        random_patterns: list[str] = []
        for _ in range(150):
            blob = rng.choice(blobs)
            if not blob:
                continue
            start = rng.randint(0, len(blob) - 1)
            length = rng.randint(1, min(28, len(blob) - start))
            random_patterns.append(blob[start:start + length])

        filter_combos = [
            {},
            {"source": "claude"},
            {"source": "codex"},
            {"source": "antigravity"},
            {"source": "cursor"},
            {"session_id": "sc-2"},
            {"scope_cwd": "/work/gamma"},
            {"project": "beta"},
            {"start_ts": 1780400000, "end_ts": 1780700000},
        ]

        for pat in adversarial_patterns:
            for flt in filter_combos:
                old_hits = _legacy_grep(recall, pat, limit=10_000, **flt)
                new_hits = recall.grep(pat, limit=10_000, time_budget_s=None, **flt)
                assert new_hits.degraded is None
                assert {_anchor_key(a) for a in new_hits} == {_anchor_key(a) for a in old_hits}, (
                    f"Mismatch for pattern={pat!r} filters={flt!r}"
                )

        for pat in random_patterns:
            old_hits = _legacy_grep(recall, pat, limit=10_000)
            new_hits = recall.grep(pat, limit=10_000, time_budget_s=None)
            assert new_hits.degraded is None
            assert {_anchor_key(a) for a in new_hits} == {_anchor_key(a) for a in old_hits}, (
                f"Random pattern mismatch for pattern={pat!r}"
            )
    finally:
        recall.store.close()


def test_grep_orders_freshest_files_first(tmp_path):
    """Freshest transcripts must be scanned and returned before older ones,
    even when older filenames sort earlier alphabetically."""
    proj = tmp_path / "projects" / "-work-app"
    proj.mkdir(parents=True)
    specs = [
        ("a-oldest.jsonl", "s-old", 1700000000, "2023-11-14T22:13:20Z"),
        ("m-middle.jsonl", "s-mid", 1740000000, "2025-02-19T21:46:40Z"),
        ("z-newest.jsonl", "s-new", 1780000000, "2026-05-28T21:46:40Z"),
    ]
    for fname, sid, mtime, iso in specs:
        p = proj / fname
        p.write_text(json.dumps({
            "type": "user", "uuid": f"{sid}-u1", "sessionId": sid,
            "cwd": "/work/app", "timestamp": iso,
            "message": {"role": "user", "content": "SHARED_TOKEN_ORDER"},
        }) + "\n", encoding="utf-8")
        os.utime(p, (mtime, mtime))

    store = Store(tmp_path / "order.db")
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    recall = Recall(store, FakeEmbedder(), None)
    try:
        top2 = recall.grep("SHARED_TOKEN_ORDER", limit=2)
        assert [h.session_id for h in top2] == ["s-new", "s-mid"]
        all3 = recall.grep("SHARED_TOKEN_ORDER", limit=10)
        assert [h.session_id for h in all3] == ["s-new", "s-mid", "s-old"]
    finally:
        store.close()


def test_grep_edge_cases_empty_long_line_corrupt_deleted_growing(tmp_path):
    """Edge cases: empty pattern, very long line spanning 1 MB blocks, corrupt
    JSON / invalid UTF-8 mid-file, deleted file, and a file appended during read."""
    proj = tmp_path / "projects" / "-work-edge"
    proj.mkdir(parents=True)

    # 1. File with a 2.5 MB single line + needle right across the 1 MB boundary
    #    and another needle at the very end, plus corrupt JSON & bad UTF-8 lines.
    long_file = proj / "long-and-corrupt.jsonl"
    prefix_len = (1024 * 1024) - 80  # puts BOUNDARY_NEEDLE across the 1 MiB read edge
    huge_payload = ("x" * prefix_len) + "BOUNDARY_NEEDLE_SPAN" + ("y" * (1500 * 1024)) + "TAIL_NEEDLE_END"
    with open(long_file, "wb") as f:
        f.write((json.dumps({
            "type": "user", "uuid": "before-corrupt", "sessionId": "s-edge",
            "cwd": "/work/edge", "timestamp": "2026-06-01T10:00:00Z",
            "message": {"role": "user", "content": "BEFORE_CORRUPT_OK"},
        }) + "\n").encode("utf-8"))
        f.write(b"{broken json line without closing brace\n")
        f.write(b"\xff\xfe\xfd not valid utf8 at all\n")
        f.write((json.dumps({
            "type": "user", "uuid": "huge-line", "sessionId": "s-edge",
            "cwd": "/work/edge", "timestamp": "2026-06-01T10:01:00Z",
            "message": {"role": "user", "content": huge_payload},
        }) + "\n").encode("utf-8"))
        f.write((json.dumps({
            "type": "user", "uuid": "after-corrupt", "sessionId": "s-edge",
            "cwd": "/work/edge", "timestamp": "2026-06-01T10:02:00Z",
            "message": {"role": "user", "content": "AFTER_CORRUPT_OK"},
        }) + "\n").encode("utf-8"))

    # 2. File that will be deleted after indexing
    doomed = proj / "doomed.jsonl"
    doomed.write_text(json.dumps({
        "type": "user", "uuid": "d1", "sessionId": "s-doomed",
        "cwd": "/work/edge", "timestamp": "2026-06-01T11:00:00Z",
        "message": {"role": "user", "content": "DOOMED_NEEDLE"},
    }) + "\n", encoding="utf-8")

    # 3. File that will be actively appended to (including a partial line) during grep
    growing = proj / "growing.jsonl"
    growing.write_text(json.dumps({
        "type": "user", "uuid": "g0", "sessionId": "s-grow",
        "cwd": "/work/edge", "timestamp": "2026-06-01T12:00:00Z",
        "message": {"role": "user", "content": "GROWING_BASE_NEEDLE"},
    }) + "\n", encoding="utf-8")

    store = Store(tmp_path / "edge.db")
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    doomed.unlink()  # deleted between indexing and grep

    recall = Recall(store, FakeEmbedder(), None)
    try:
        # Empty pattern & control-char pattern
        assert recall.grep("") == []
        assert recall.grep("").degraded is None
        assert recall.grep("a\nb") == []

        # Long line crossing 1 MiB block boundary + tail
        assert [h.uuid for h in recall.grep("BOUNDARY_NEEDLE_SPAN")] == ["huge-line"]
        assert [h.uuid for h in recall.grep("TAIL_NEEDLE_END")] == ["huge-line"]

        # Corrupt lines mid-file skipped cleanly; turns before and after survive
        assert [h.uuid for h in recall.grep("BEFORE_CORRUPT_OK")] == ["before-corrupt"]
        assert [h.uuid for h in recall.grep("AFTER_CORRUPT_OK")] == ["after-corrupt"]

        # Deleted file skipped without error
        assert recall.grep("DOOMED_NEEDLE") == []

        # Concurrent writer appending full lines + a trailing incomplete JSON line
        stop = threading.Event()
        writer_errors: list[BaseException] = []

        def writer():
            try:
                for i in range(1, 25):
                    if stop.is_set():
                        break
                    with open(growing, "ab") as h:
                        h.write((json.dumps({
                            "type": "user", "uuid": f"g{i}", "sessionId": "s-grow",
                            "cwd": "/work/edge", "timestamp": "2026-06-01T12:01:00Z",
                            "message": {"role": "user", "content": f"GROWING_BASE_NEEDLE #{i}"},
                        }) + "\n").encode("utf-8"))
                        h.flush()
                with open(growing, "ab") as h:
                    # Half-written line at EOF (must be ignored safely, never crash)
                    h.write(b'{"type":"user","uuid":"half","content":"GROWING_BASE_NEEDLE')
            except BaseException as exc:  # noqa: BLE001
                writer_errors.append(exc)

        t = threading.Thread(target=writer)
        t.start()
        for _ in range(5):
            hits = recall.grep("GROWING_BASE_NEEDLE", limit=50)
            assert hits and any(h.uuid == "g0" for h in hits)
        stop.set()
        t.join()
        assert writer_errors == []
        # Final scan sees the base hit and survives the trailing partial line
        final_hits = recall.grep("GROWING_BASE_NEEDLE", limit=50)
        assert final_hits and any(h.uuid == "g0" for h in final_hits)
    finally:
        store.close()


def test_grep_time_budget_over_hub_http_reaches_mcp_notice(tmp_path, monkeypatch):
    """End-to-end user scenario over real HTTP:
    hub/app.py -> hub/remote.py -> server.py.
    1) Healthy grep returns anchors with owner, degraded=None, no notice, and
       expand_around resolves a raw tool_result anchor over HTTP.
    2) When grep exceeds its time budget on the hub, HTTP returns 200 with the
       freshest partial hits and `degraded` set, RemoteRecall preserves it, and
       server.grep attaches `notice` telling the model to inform the user.
    """
    hub_root = tmp_path / "hub"
    alice_proj = hub_root / "transcripts" / "alice" / "claude" / "-work-hubproj"
    alice_proj.mkdir(parents=True)

    # Create 20 transcripts with distinct timestamps so partial scan stops partway
    for i in range(20):
        p = alice_proj / f"s-{i:02d}.jsonl"
        ts = 1780000000 + i * 3600
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        rows = [
            {
                "type": "user", "uuid": f"u-{i}", "sessionId": f"s-{i:02d}",
                "cwd": "/work/hubproj", "timestamp": iso,
                "message": {"role": "user", "content": f"Session {i} notes"},
            },
            {
                "type": "user", "uuid": f"t-{i}", "sessionId": f"s-{i:02d}",
                "cwd": "/work/hubproj", "timestamp": iso,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "content": f"HUB_TOOL_NEEDLE_{i:02d} SHARED_HUB_MARK"},
                ]},
            },
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        os.utime(p, (ts, ts))

    hub = Hub(hub_root)
    index_all(hub, embedder=FakeEmbedder())
    member_key = hub.keys.issue("alice")

    # Controlled budget wrapper: lets us test normal AND tight-budget modes over real HTTP
    budget_box = {"budget": 20.0, "delay_per_file": 0.0}

    def factory():
        store = Store(hub.db_path, read_only=True, shared=True)
        base = Recall(store, FakeEmbedder(), None)
        orig_grep = base.grep

        def paced_grep(*args, **kwargs):
            # Inject a tiny per-file delay only in the tight-budget subtest
            if budget_box["delay_per_file"] > 0:
                orig_meta = base._file_chunk_meta

                def slow_meta(path):
                    time.sleep(budget_box["delay_per_file"])
                    return orig_meta(path)

                base._file_chunk_meta = slow_meta
                try:
                    return orig_grep(*args, time_budget_s=budget_box["budget"], **kwargs)
                finally:
                    base._file_chunk_meta = orig_meta
            return orig_grep(*args, time_budget_s=budget_box["budget"], **kwargs)

        base.grep = paced_grep
        return base

    hub._recall_factory = factory
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"

    try:
        remote = RemoteRecall(HubConfig(url=url, key=member_key))
        monkeypatch.setattr(server, "_recall", remote)
        monkeypatch.setattr(server, "_recall_handle", None)

        # 1. Healthy grep over HTTP -> finds tool-only turn, carries owner, no degraded/notice
        res = server.grep("HUB_TOOL_NEEDLE_19", limit=5)
        assert res["degraded"] is None and "notice" not in res
        assert len(res["anchors"]) == 1
        hit = res["anchors"][0]
        assert hit["session_id"] == "s-19" and hit["uuid"] == "t-19"
        assert hit["owner"] == "alice"

        # Anchor from grep expands cleanly over HTTP
        expanded = server.expand_around(hit["session_id"], hit["uuid"], before=1, after=0)
        assert expanded and any("HUB_TOOL_NEEDLE_19" in t["content"] for t in expanded)

        # Empty pattern via server/RemoteRecall returns clean empty dict without 400
        assert server.grep("") == {"anchors": [], "degraded": None}

        # Raw HTTP /v1/grep with empty pattern still returns 400
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        try:
            conn.request(
                "POST", "/v1/grep",
                body=json.dumps({"pattern": ""}).encode(),
                headers={"Authorization": f"Bearer {member_key}", "Content-Type": "application/json"},
            )
            assert conn.getresponse().status == 400
        finally:
            conn.close()

        # 2. Tight time budget: scans a few freshest files, then stops early with degraded + notice
        budget_box["budget"] = 0.03
        budget_box["delay_per_file"] = 0.015
        partial = server.grep("SHARED_HUB_MARK", limit=20)
        assert partial["degraded"] and partial["degraded"].startswith("partial:")
        assert "notice" in partial and "TELL THE USER" in partial["notice"]
        assert "partial:" in partial["notice"]
        # Returned hits are strictly the freshest sessions scanned before budget expired
        assert 1 <= len(partial["anchors"]) < 20
        assert partial["anchors"][0]["session_id"] == "s-19"
    finally:
        httpd.shutdown()
        httpd.server_close()
        monkeypatch.setattr(server, "_recall", None)
        monkeypatch.setattr(server, "_recall_handle", None)


def test_cli_grep_warns_on_stderr_when_partial(tmp_path, monkeypatch, capsys):
    """CLI `session-recall grep` prints matches to stdout and a warning to stderr
    when the time budget triggers."""
    proj = tmp_path / "projects" / "-work-cli"
    proj.mkdir(parents=True)
    for i in range(6):
        p = proj / f"s{i}.jsonl"
        p.write_text(json.dumps({
            "type": "user", "uuid": f"u{i}", "sessionId": f"s{i}",
            "cwd": "/work/cli", "timestamp": "2026-06-01T10:00:00Z",
            "message": {"role": "user", "content": "CLI_PARTIAL_MARK"},
        }) + "\n", encoding="utf-8")
    db = tmp_path / "cli.db"
    store = Store(db)
    index_corpus(store, FakeEmbedder(), tmp_path / "projects")
    store.close()

    monkeypatch.setattr(sr_config, "DB_PATH", db)
    orig_grep = Recall.grep

    def tiny_budget(self, *args, **kwargs):
        orig_meta = self._file_chunk_meta

        def slow_meta(path):
            time.sleep(0.015)
            return orig_meta(path)

        self._file_chunk_meta = slow_meta
        try:
            return orig_grep(self, *args, time_budget_s=0.025, **kwargs)
        finally:
            self._file_chunk_meta = orig_meta

    monkeypatch.setattr(Recall, "grep", tiny_budget)
    rc = cli.main(["grep", "CLI_PARTIAL_MARK", "--limit", "100"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "CLI_PARTIAL_MARK" in captured.out
    assert "partial:" in captured.err
