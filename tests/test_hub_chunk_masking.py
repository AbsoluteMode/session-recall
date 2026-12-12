"""Secret masking across chunk boundaries on the real client -> HTTP -> server path.

Both layers (client regex redaction in `hub/client.py` and server Doppler
masking in `hub/app.py` + `hub/storage.py`) must survive secrets cut by
`CHUNK_BYTES`, single lines longer than a chunk, secrets longer than a chunk,
and uploads interrupted and resumed mid-secret — without breaking raw-byte
offset accounting.
"""

import base64
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from session_recall.hub import client as hub_client
from session_recall.hub import storage
from session_recall.hub.app import Hub, make_handler
from session_recall.hub.client import HubClient, join, push
from session_recall.hub.masking import SecretMap

ANTHROPIC = "sk-ant-api03-" + "B" * 40           # 53 bytes
PEM_HEADER = "-----BEGIN RSA PRIVATE KEY-----"   # 31 bytes, contains spaces
SSH_PW = "Xk39dmPQ7wLz2vRt"                      # 16 bytes
LONG_PW = "Z9x8c7v6b5n4m3k2j1h0g9f8d7s6a5p4q3w2e1r0"  # 40 bytes
REL = "claude/-Users-egor-proj/sess-a.jsonl"


@pytest.fixture
def hub(tmp_path):
    h = Hub(tmp_path / "hub", recall_factory=lambda: None)
    SecretMap.build({
        "infra/SSH_PASSWORD": SSH_PW,
        "infra/LONG_SECRET": LONG_PW,
    }, salt="test-salt").save(h.secrets_path)
    return h


@pytest.fixture
def url(hub):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def env(url, hub, tmp_path):
    key = hub.keys.issue("egor")
    cfg = join(url, key, path=tmp_path / "hub.json")
    claude = tmp_path / "claude-projects" / "-Users-egor-proj"
    claude.mkdir(parents=True)
    roots = {
        "claude_root": tmp_path / "claude-projects",
        "codex_sessions": tmp_path / "no-codex",
        "codex_archive": tmp_path / "no-archive",
        "antigravity_dirs": (),
        "outbox": tmp_path / "outbox",
    }
    return cfg, hub, url, key, claude / "sess-a.jsonl", roots


def _ingest_raw(url: str, key: str, data: bytes, offset: int = 0,
                rel: str = REL, raw_len: int | None = None) -> dict:
    body = {"path": rel, "offset": offset,
            "data": base64.b64encode(data).decode()}
    if raw_len is not None:
        body["raw_len"] = raw_len
    req = urllib.request.Request(
        url + "/v1/ingest", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read())


def test_doppler_secret_split_across_client_chunk_boundary_is_masked(
        env, monkeypatch):
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 64)

    # Place SSH_PW so byte 64 lands right in the middle of the 16-byte secret.
    prefix = '{"text":"' + "a" * 46 + " "
    assert len(prefix.encode()) == 56
    content = f'{prefix}{SSH_PW} tail"}}\n'
    raw = content.encode()
    assert raw[56:72] == SSH_PW.encode()
    sess.write_bytes(raw)

    push(cfg, roots=roots)

    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert SSH_PW not in stored
    assert "${infra/SSH_PASSWORD}" in stored
    assert hub.ledger.read("egor")[REL] == len(raw)
    assert push(cfg, roots=roots)["files"] == 0


def test_client_regex_secret_split_across_chunk_boundary_never_leaves_machine(
        env, monkeypatch):
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 64)

    # Put `sk-ant-ap` before byte 64 and `i03-BBB...` after byte 64.
    prefix = '{"text":"' + "a" * 45 + " "
    assert len(prefix.encode()) == 55
    content = f'{prefix}{ANTHROPIC} end"}}\n'
    raw = content.encode()
    sess.write_bytes(raw)

    wire_payloads: list[bytes] = []
    real_send = HubClient.send

    def spy_send(self, rel, offset, data, raw_len):
        wire_payloads.append(data)
        return real_send(self, rel, offset, data, raw_len)

    monkeypatch.setattr(HubClient, "send", spy_send)

    stats = push(cfg, roots=roots)

    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert stats["redacted"] == 1
    assert ANTHROPIC.encode() not in b"".join(wire_payloads)
    assert b"sk-ant-api03-" not in b"".join(wire_payloads)
    assert ANTHROPIC not in stored
    assert "[REDACTED:anthropic-key]" in stored
    assert hub.ledger.read("egor")[REL] == len(raw)
    assert push(cfg, roots=roots)["files"] == 0


def test_direct_http_ingest_masks_doppler_secret_split_across_two_requests(env):
    """Even if an older client or a crash splits a Doppler secret across two
    HTTP requests, the hub masks it before the second half lands on disk."""
    _, hub, url, key, _, _ = env
    line = json.dumps({"text": f"sshpass -p {SSH_PW} root@host"}).encode() + b"\n"
    cut = line.index(SSH_PW.encode()) + 8       # right through the middle
    part1, part2 = line[:cut], line[cut:]

    r1 = _ingest_raw(url, key, part1, offset=0)
    r2 = _ingest_raw(url, key, part2, offset=len(part1))

    stored = storage.resolve(hub.transcripts, "egor", REL).read_bytes()
    assert SSH_PW.encode() not in stored
    assert b"${infra/SSH_PASSWORD}" in stored
    assert r1["size"] == len(part1)
    assert r2["size"] == len(line)
    assert r2["masked"] == 1
    assert json.loads(stored.decode())["text"] == "sshpass -p ${infra/SSH_PASSWORD} root@host"


def test_single_line_longer_than_chunk_masks_both_layers(env, monkeypatch):
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 64)

    # One ~240-byte JSONL line with no internal newlines, crossing multiple
    # 64-byte boundaries with both a format key and a Doppler password.
    body_text = (
        "x" * 50 + " " + ANTHROPIC + " " + "y" * 40 + " " + SSH_PW + " " + "z" * 40
    )
    raw = (json.dumps({"text": body_text}) + "\n").encode()
    assert len(raw) > 3 * 64
    sess.write_bytes(raw)

    stats = push(cfg, roots=roots)

    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert stats["redacted"] == 1
    assert ANTHROPIC not in stored
    assert SSH_PW not in stored
    parsed = json.loads(stored)
    assert "[REDACTED:anthropic-key]" in parsed["text"]
    assert "${infra/SSH_PASSWORD}" in parsed["text"]
    assert hub.ledger.read("egor")[REL] == len(raw)
    assert push(cfg, roots=roots)["files"] == 0


def test_secret_longer_than_chunk_is_masked_on_client_and_server(
        env, monkeypatch):
    cfg, hub, url, key, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 24)

    # All three secrets are strictly longer than CHUNK_BYTES (24):
    # ANTHROPIC=53 B, PEM_HEADER=31 B (with spaces!), LONG_PW=40 B.
    raw = (json.dumps({
        "a": ANTHROPIC,
        "b": PEM_HEADER,
        "c": LONG_PW,
    }) + "\n").encode()
    sess.write_bytes(raw)

    stats = push(cfg, roots=roots)
    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert stats["redacted"] == 2
    for secret in (ANTHROPIC, PEM_HEADER, LONG_PW):
        assert secret not in stored
    parsed = json.loads(stored)
    assert parsed == {
        "a": "[REDACTED:anthropic-key]",
        "b": "[REDACTED:private-key-pem]",
        "c": "${infra/LONG_SECRET}",
    }
    assert hub.ledger.read("egor")[REL] == len(raw)
    assert push(cfg, roots=roots)["files"] == 0

    # Also test server directly receiving LONG_PW (40 B) across THREE 16-byte requests.
    rel2 = "claude/-Users-egor-proj/sess-b.jsonl"
    raw2 = (json.dumps({"pw": LONG_PW}) + "\n").encode()
    off = 0
    for i in range(0, len(raw2), 16):
        piece = raw2[i:i + 16]
        _ingest_raw(url, key, piece, offset=off, rel=rel2)
        off += len(piece)
    stored2 = storage.resolve(hub.transcripts, "egor", rel2).read_text()
    assert LONG_PW not in stored2
    assert json.loads(stored2) == {"pw": "${infra/LONG_SECRET}"}
    assert hub.ledger.read("egor")[rel2] == len(raw2)


def test_empty_file_and_file_shorter_than_chunk(env, monkeypatch):
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 256)

    empty = sess.parent / "empty.jsonl"
    empty.write_bytes(b"")
    short_raw = (json.dumps({"pw": SSH_PW}) + "\n").encode()
    assert len(short_raw) < 256
    sess.write_bytes(short_raw)

    stats = push(cfg, roots=roots)
    assert stats["failed"] == 0
    assert stats["files"] == 1                  # empty file has 0 bytes to send
    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert SSH_PW not in stored and "${infra/SSH_PASSWORD}" in stored
    assert hub.ledger.read("egor")[REL] == len(short_raw)


def test_interrupt_and_resume_mid_secret_doppler_and_client(env, monkeypatch):
    """Upload cuts off right in the middle of a secret; a later push resumes
    from the hub's manifest and leaves zero unmasked secret bytes on disk."""
    cfg, hub, url, key, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 64)

    # 1) Doppler secret interrupted mid-value, then resumed via push().
    doppler_raw = (json.dumps({"text": f"pass {SSH_PW} ok"}) + "\n").encode()
    sess.write_bytes(doppler_raw)
    cut_d = doppler_raw.index(SSH_PW.encode()) + 7
    _ingest_raw(url, key, doppler_raw[:cut_d], offset=0, rel=REL)
    assert hub.ledger.read("egor")[REL] == cut_d

    push(cfg, roots=roots)
    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert SSH_PW not in stored
    assert json.loads(stored) == {"text": "pass ${infra/SSH_PASSWORD} ok"}
    assert hub.ledger.read("egor")[REL] == len(doppler_raw)
    assert push(cfg, roots=roots)["files"] == 0

    # 2) Client regex secret interrupted mid-key, then resumed via push().
    sess2 = sess.parent / "sess-c.jsonl"
    rel2 = "claude/-Users-egor-proj/sess-c.jsonl"
    client_raw = (json.dumps({"text": f"key {ANTHROPIC} ok"}) + "\n").encode()
    sess2.write_bytes(client_raw)
    cut_c = client_raw.index(ANTHROPIC.encode()) + 10
    _ingest_raw(url, key, client_raw[:cut_c], offset=0, rel=rel2)
    assert hub.ledger.read("egor")[rel2] == cut_c

    push(cfg, roots=roots)
    stored2 = storage.resolve(hub.transcripts, "egor", rel2).read_text()
    assert ANTHROPIC not in stored2
    assert "sk-ant-api03-" not in stored2
    assert json.loads(stored2) == {"text": "key [REDACTED:anthropic-key] ok"}
    assert hub.ledger.read("egor")[rel2] == len(client_raw)
    assert push(cfg, roots=roots)["files"] == 0


def test_json_escaped_newline_before_secret_split_across_requests(env):
    """A JSON \\n escape right before a Doppler secret may be cut between
    `\\` and `n` or between `n` and the secret."""
    _, hub, url, key, _, _ = env
    raw = (json.dumps({"text": f"line1\n{SSH_PW}"}) + "\n").encode()
    esc = raw.index(b"\\n" + SSH_PW.encode())

    for idx, split_at in enumerate((esc + 1, esc + 2, esc + 8)):
        rel = f"claude/-Users-egor-proj/esc-{idx}.jsonl"
        _ingest_raw(url, key, raw[:split_at], offset=0, rel=rel)
        _ingest_raw(url, key, raw[split_at:], offset=split_at, rel=rel)
        stored = storage.resolve(hub.transcripts, "egor", rel).read_text()
        assert SSH_PW not in stored, split_at
        assert json.loads(stored) == {"text": "line1\n${infra/SSH_PASSWORD}"}
        assert hub.ledger.read("egor")[rel] == len(raw)


def test_two_pushes_in_a_row_and_appended_tail_stay_aligned(env, monkeypatch):
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 64)

    first_part = (
        json.dumps({"turn": 1, "text": "a" * 45 + " " + ANTHROPIC}) + "\n"
        + json.dumps({"turn": 2, "text": "b" * 45 + " " + SSH_PW}) + "\n"
    ).encode()
    sess.write_bytes(first_part)

    s1 = push(cfg, roots=roots)
    assert s1["files"] == 1 and s1["uploaded_bytes"] == len(first_part)
    # Immediate second push: zero bytes, even though stored length != raw length.
    s2 = push(cfg, roots=roots)
    assert s2["files"] == 0 and s2["uploaded_bytes"] == 0

    # Append more data with another boundary-straddling secret and push again.
    tail = (
        json.dumps({"turn": 3, "text": "c" * 45 + " " + LONG_PW}) + "\n"
    ).encode()
    with open(sess, "ab") as fh:
        fh.write(tail)

    s3 = push(cfg, roots=roots)
    assert s3["files"] == 1 and s3["uploaded_bytes"] == len(tail)
    s4 = push(cfg, roots=roots)
    assert s4["files"] == 0 and s4["uploaded_bytes"] == 0

    lines = storage.resolve(hub.transcripts, "egor", REL).read_text().splitlines()
    assert [json.loads(ln)["turn"] for ln in lines] == [1, 2, 3]
    joined = "\n".join(lines)
    for secret in (ANTHROPIC, SSH_PW, LONG_PW):
        assert secret not in joined
    assert "[REDACTED:anthropic-key]" in lines[0]
    assert "${infra/SSH_PASSWORD}" in lines[1]
    assert "${infra/LONG_SECRET}" in lines[2]


def test_unbroken_blob_past_extend_cap_still_chunks_cleanly(env, monkeypatch):
    """A huge single token (e.g. base64 image) past CHUNK_BYTES + MAX_TOKEN_EXTEND
    must be cut at the cap instead of growing unboundedly, without losing bytes."""
    cfg, hub, _, _, sess, roots = env
    monkeypatch.setattr(hub_client, "CHUNK_BYTES", 32)
    monkeypatch.setattr(hub_client, "MAX_TOKEN_EXTEND", 48)

    blob = "A" * 200
    raw = (json.dumps({"blob": blob, "k": ANTHROPIC, "p": SSH_PW}) + "\n").encode()
    sess.write_bytes(raw)

    chunks_seen: list[int] = []
    real_send = HubClient.send

    def spy_send(self, rel, offset, data, raw_len):
        chunks_seen.append(raw_len)
        return real_send(self, rel, offset, data, raw_len)

    monkeypatch.setattr(HubClient, "send", spy_send)

    push(cfg, roots=roots)

    assert max(chunks_seen) <= 32 + 48
    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    parsed = json.loads(stored)
    assert parsed == {
        "blob": blob,
        "k": "[REDACTED:anthropic-key]",
        "p": "${infra/SSH_PASSWORD}",
    }
    assert hub.ledger.read("egor")[REL] == len(raw)
    assert push(cfg, roots=roots)["files"] == 0


def test_multiple_consecutive_split_secrets_keep_server_offsets_aligned(env):
    """Direct HTTP ingest where two Doppler secrets (shrinking and growing on
    masking) are each split across chunk boundaries in the same file."""
    _, hub, url, key, _, _ = env
    # LONG_PW (40 B) shrinks to ${infra/LONG_SECRET} (20 B);
    # SSH_PW (16 B) grows to ${infra/SSH_PASSWORD} (21 B).
    raw = (json.dumps({"a": LONG_PW, "b": SSH_PW}) + "\n").encode()
    c1 = raw.index(LONG_PW.encode()) + 20       # mid-LONG_PW
    c2 = raw.index(SSH_PW.encode()) + 9         # mid-SSH_PW

    _ingest_raw(url, key, raw[:c1], offset=0)
    _ingest_raw(url, key, raw[c1:c2], offset=c1)
    r3 = _ingest_raw(url, key, raw[c2:], offset=c2)

    stored = storage.resolve(hub.transcripts, "egor", REL).read_text()
    assert LONG_PW not in stored and SSH_PW not in stored
    assert json.loads(stored) == {
        "a": "${infra/LONG_SECRET}",
        "b": "${infra/SSH_PASSWORD}",
    }
    assert r3["size"] == len(raw)
    assert hub.ledger.read("egor")[REL] == len(raw)

