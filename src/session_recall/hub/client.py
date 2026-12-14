"""The member side: enroll once, then keep the hub current.

Two commands are the whole surface. `join` stores the URL and the key the
operator handed over; `push` walks the local transcript roots and uploads what
the hub does not have yet. Everything else — embedding, indexing, answering —
happens on the server, which is the point: a member installs, joins, and never
thinks about it again.

Uploads are incremental by construction. Transcripts only ever grow, so the
hub's manifest of "bytes consumed per file" is enough to compute the tail to
send; a re-push after a day of work moves kilobytes, not gigabytes. A file
that has SHRUNK locally was rewritten rather than appended to, and is re-sent
whole — the only way for the two sides to converge again.

Redaction happens here, before anything leaves the machine, and it is
deliberately the weaker of the two secret defences: it matches formats, so it
catches an API key and cannot catch a password. The hub's Doppler map catches
what the team actually stores. Doing the format pass client-side means those
findings never travel at all.
"""

import base64
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .. import config
from ..share.scanner import has_secret_crossing, redact
from ..transcripts import (ANTIGRAVITY_SUMMARY_SIDECAR, antigravity_sidecar_text,
                           antigravity_summaries, antigravity_transcript_files)
from . import storage, transport

CONFIG_PATH = config.DATA_DIR / "hub.json"
# Sized from the first real deploy, not from taste. At 256 KB a 3.5 GB
# history moved at ~0.1 MB/s: every chunk is its own request, and urllib
# opens a fresh connection each time, so the cost was one TLS handshake plus
# one fsync per 256 KB rather than the bytes themselves. 4 MB cuts that by
# 16x and still leaves room under the hub's 16 MB body cap once base64
# expands it by a third (the body is gzipped on top, so the wire figure is
# lower again).
CHUNK_BYTES = 4 * 1024 * 1024
# How far a chunk may stretch past CHUNK_BYTES to keep a single unbroken token
# (e.g. a secret longer than CHUNK_BYTES) intact without approaching MAX_BODY.
MAX_TOKEN_EXTEND = 64 * 1024
_TIMEOUT_S = 300          # a 4 MB chunk on a slow uplink outlasts 60s
_PEM_OPEN_RE = re.compile(rb"-----BEGIN[A-Z ]*$")
_SOFT_DELIMS = frozenset(b" \t\r")
_HARD_DELIMS = frozenset(b'"{}[]')

# WHY: docs/decisions/2026-12-12-hub-consent-and-chunk-masking.md
# Bump whenever CONSENT changes what leaves the machine. Machines whose
# hub.json carries an older version (or none — treated as v1 when
# consented > 0) must confirm the new text before pushing again.
CONSENT_VERSION = 2

CONSENT = """\
Подключение к общему индексу команды

Что произойдёт: транскрипты твоих сессий Claude Code, Codex (включая архив)
и Antigravity (по одному логу на беседу без субагентов, плюс сводка рабочих
папок) — включая промпты, ответы, вызовы инструментов и их вывод — будут
загружаться на сервер команды и станут доступны для поиска ВСЕМ участникам,
а не только тебе.

Что НЕ загружается: история Cursor остаётся только на твоей машине (она
хранится в локальной базе SQLite, а не в файлах).

Что защищено: перед отправкой вырезаются ключи и токены известных форматов,
а на сервере дополнительно маскируются все значения, которые команда хранит
в Doppler. Это тревожная растяжка, а не гарантия — личное в рабочие сессии
лучше не писать.

Отключиться можно в любой момент: `session-recall hub leave`. Уже загруженное
при этом остаётся на сервере — попроси оператора удалить.
"""


class HubError(RuntimeError):
    pass


class ConsentRequired(HubError):
    """The saved hub config predates the current CONSENT text."""


class _NotFound(HubError):
    """The hub has no such route: an older hub than this client."""


@dataclass
class HubConfig:
    url: str
    key: str
    consented: int = 0
    # "guest": the key may only ask the explorer. Such a machine sends nothing.
    scope: str = "member"
    consent_version: int = 0

    @classmethod
    def load(cls, path: Path | None = None) -> "HubConfig | None":
        try:
            data = json.loads(Path(path or CONFIG_PATH).read_text())
        except (OSError, ValueError):
            return None
        if not data.get("url") or not data.get("key"):
            return None
        consented = int(data.get("consented", 0))
        raw_ver = data.get("consent_version")
        # Configs written before consent_version existed agreed to v1
        # (Claude Code and Codex only), never to Antigravity.
        consent_version = (int(raw_ver) if raw_ver is not None
                           else (1 if consented else 0))
        return cls(data["url"].rstrip("/"), data["key"],
                   consented, data.get("scope") or "member", consent_version)

    def save(self, path: Path | None = None) -> None:
        path = Path(path or CONFIG_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 0600 before the key is written, not after: a world-readable moment
        # is all it takes on a shared machine.
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"url": self.url, "key": self.key,
                       "consented": self.consented, "scope": self.scope,
                       "consent_version": self.consent_version}, fh, indent=2)

    def accept_consent(self, path: Path | None = None) -> None:
        self.consented = int(time.time())
        self.consent_version = CONSENT_VERSION
        self.save(path)


class HubClient:
    def __init__(self, cfg: HubConfig, timeout: int = _TIMEOUT_S):
        self.cfg = cfg
        self.timeout = timeout

    def _post(self, path: str, body: dict) -> dict:
        raw = gzip.compress(json.dumps(body).encode())
        request = urllib.request.Request(
            self.cfg.url + path, data=raw,
            headers={"Content-Type": "application/json",
                     "Content-Encoding": "gzip",
                     "Authorization": f"Bearer {self.cfg.key}"})
        try:
            with transport.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as failure:
            detail = ""
            try:
                detail = json.loads(failure.read()).get("error", "")
            except Exception:                              # noqa: BLE001
                pass
            if failure.code == 401:
                raise HubError(
                    "hub rejected the key — it may have been revoked; "
                    "ask the operator for a new one") from failure
            if failure.code == 409:
                raise _Conflict() from failure
            if failure.code == 404:
                raise _NotFound(f"hub error 404: {detail}") from failure
            raise HubError(f"hub error {failure.code}: {detail}") from failure
        except urllib.error.URLError as failure:
            raise HubError(f"hub unreachable: {failure.reason}") from failure

    def whoami(self) -> dict:
        return self._post("/v1/whoami", {})

    def manifest(self) -> dict[str, int]:
        return self._post("/v1/ingest/manifest", {}).get("files", {})

    def send(self, rel: str, offset: int, data: bytes, raw_len: int) -> int:
        return self._post("/v1/ingest", {
            "path": rel, "offset": offset, "raw_len": raw_len,
            "data": base64.b64encode(data).decode()})["size"]


class _Conflict(Exception):
    """The hub holds a different length than we assumed — resend from zero."""


def local_files(claude_root: Path | None = None,
                codex_sessions: Path | None = None,
                codex_archive: Path | None = None,
                antigravity_dirs: Iterable[Path] | None = None,
                outbox: Path | None = None) -> list[tuple[str, Path]]:
    """(relative path on the hub, local file) for everything uploadable.

    Cursor is absent by design: its history lives in a SQLite store, not in
    files, so there is nothing to ship byte-for-byte. It stays local until the
    hub speaks that format too.

    Antigravity ships one canonical transcript per conversation (the same pick
    the local indexer makes) plus, per app surface, a sidecar exported from
    its SQLite store into `outbox` — the hub has no copy of that store.
    """
    claude_root = config.CLAUDE_PROJECTS if claude_root is None else claude_root
    codex_sessions = config.CODEX_SESSIONS if codex_sessions is None else codex_sessions
    codex_archive = (config.CODEX_ARCHIVED_SESSIONS if codex_archive is None
                     else codex_archive)
    antigravity_dirs = (config.antigravity_dirs() if antigravity_dirs is None
                        else tuple(antigravity_dirs))
    outbox = config.DATA_DIR / "hub-outbox" if outbox is None else Path(outbox)

    found: list[tuple[str, Path]] = []
    if Path(claude_root).is_dir():
        for project in sorted(Path(claude_root).iterdir()):
            if not project.is_dir():
                continue
            # Non-recursive, matching the indexer: nested files are subagent
            # sidechains, which the extractor does not treat as sessions.
            for jsonl in sorted(project.glob("*.jsonl")):
                found.append((f"claude/{project.name}/{jsonl.name}", jsonl))
    for root, prefix in ((codex_sessions, "codex"),
                         (codex_archive, "codex/archived")):
        if not Path(root).is_dir():
            continue
        for jsonl in sorted(Path(root).rglob("*.jsonl")):
            rel = jsonl.relative_to(root).as_posix()
            found.append((f"{prefix}/{rel}", jsonl))
    found.extend(_antigravity_files(antigravity_dirs, outbox))
    return found


def _antigravity_files(roots: tuple[Path, ...],
                       outbox: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    surfaces: dict[Path, str] = {}
    for transcript in antigravity_transcript_files(roots):
        # .../<surface>/brain/<id>/.system_generated/logs/<file>
        app_dir, conv_id = transcript.parents[4], transcript.parents[2].name
        summary = (antigravity_summaries(app_dir) or {}).get(conv_id)
        if summary is not None and summary[1]:
            continue        # a subagent: the hub would not index it either
        surfaces[app_dir] = app_dir.name
        found.append((f"antigravity/{app_dir.name}/brain/{conv_id}/logs/"
                       f"{transcript.name}", transcript))
    for app_dir, surface in sorted(surfaces.items()):
        text = antigravity_sidecar_text(app_dir)
        if not text:
            continue
        sidecar = outbox / "antigravity" / surface / ANTIGRAVITY_SUMMARY_SIDECAR
        # Rewrite only on change: an untouched file keeps its size, so the
        # manifest comparison sees nothing to send.
        try:
            unchanged = sidecar.read_text(encoding="utf-8") == text
        except OSError:
            unchanged = False
        if not unchanged:
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text(text, encoding="utf-8")
        found.append((f"antigravity/{surface}/{ANTIGRAVITY_SUMMARY_SIDECAR}", sidecar))
    return found


def push(cfg: HubConfig, progress=None, roots: dict | None = None) -> dict:
    """Bring the hub up to date with this machine. Returns a summary.

    One file failing does not abort the run: a member's history is thousands
    of independent transcripts, and stopping at the first unreadable one would
    mean the whole push never completes.
    """
    progress = progress or (lambda _msg: None)
    if cfg.scope == "guest":
        # A guest machine only asks; its own sessions stay here. The Stop hook
        # still calls sync, so this must be a quiet no-op, not an error.
        return {"files": 0, "uploaded_bytes": 0, "redacted": 0, "skipped": 0,
                "failed": 0, "guest": True}
    if cfg.consent_version < CONSENT_VERSION:
        raise ConsentRequired(
            f"consent v{CONSENT_VERSION} required (saved v{cfg.consent_version}): "
            "run `session-recall hub push` to review the updated disclosure and "
            "confirm, or `session-recall hub leave` to disconnect")
    client = HubClient(cfg)
    have = client.manifest()
    files = local_files(**(roots or {}))

    stats = {"files": 0, "uploaded_bytes": 0, "redacted": 0,
             "skipped": 0, "failed": 0}
    for rel, path in files:
        if not storage.is_safe_rel(rel):
            # A name the hub would reject. Warn rather than fail: it is one
            # project directory, not the push.
            progress(f"skip (unsupported name): {rel}")
            stats["skipped"] += 1
            continue
        try:
            stats["uploaded_bytes"] += _push_one(
                client, rel, path, have.get(rel, 0), stats, progress)
        except HubError:
            raise                    # auth/network: the whole run is doomed
        except Exception as failure:                       # noqa: BLE001
            progress(f"failed: {rel}: {type(failure).__name__}: {failure}")
            stats["failed"] += 1
    return stats


def _read_chunk(fh, chunk_bytes: int,
                max_extend: int | None = None) -> bytes:
    """Read one chunk without cutting a secret across the boundary.

    Prefers a newline (complete JSONL lines), then safe whitespace (never
    inside `-----BEGIN ... PRIVATE KEY-----`), then JSON structural delimiters.
    When a single token is longer than `chunk_bytes`, stretches forward up to
    `max_extend` bytes to keep it whole.
    """
    # WHY: docs/decisions/2026-12-12-hub-consent-and-chunk-masking.md
    if max_extend is None:
        max_extend = MAX_TOKEN_EXTEND
    cursor = fh.tell()
    buf = fh.read(chunk_bytes + 1)
    if not buf or len(buf) <= chunk_bytes:
        return buf

    window = buf[:chunk_bytes]
    nl = window.rfind(b"\n")
    if nl != -1:
        cut = nl + 1
        fh.seek(cursor + cut)
        return window[:cut]

    for i in range(len(window) - 1, -1, -1):
        if window[i] in _SOFT_DELIMS and not _PEM_OPEN_RE.search(window[:i + 1]):
            cut = i + 1
            fh.seek(cursor + cut)
            return window[:cut]

    for i in range(len(window) - 1, -1, -1):
        if window[i] in _HARD_DELIMS:
            cut = i + 1
            fh.seek(cursor + cut)
            return window[:cut]

    # Single unbroken token longer than chunk_bytes: extend until a delimiter
    # or the safety cap.
    limit = chunk_bytes + max_extend
    scan_from = chunk_bytes
    while True:
        for pos in range(scan_from, len(buf)):
            b = buf[pos]
            if b == ord("\n"):
                cut = pos + 1
                fh.seek(cursor + cut)
                return buf[:cut]
            if b in _SOFT_DELIMS and not _PEM_OPEN_RE.search(buf[:pos + 1]):
                cut = pos + 1
                fh.seek(cursor + cut)
                return buf[:cut]
            if b in _HARD_DELIMS:
                fh.seek(cursor + pos)
                return buf[:pos]
        if len(buf) >= limit:
            fh.seek(cursor + limit)
            return buf[:limit]
        scan_from = len(buf)
        more = fh.read(min(4096, limit - len(buf)))
        if not more:
            return buf
        buf += more


def _secret_crosses_offset(fh, offset: int,
                           max_extend: int | None = None) -> bool:
    """True if resuming at `offset` starts mid-way through a client-redacted secret."""
    if max_extend is None:
        max_extend = MAX_TOKEN_EXTEND
    if offset <= 0:
        return False
    fh.seek(offset - 1)
    if fh.read(1) == b"\n":
        return False
    win_start = max(0, offset - max_extend)
    fh.seek(win_start)
    rel = offset - win_start
    buf = fh.read(rel + max_extend)
    left = buf[:rel].decode("utf-8", errors="surrogateescape")
    right = buf[rel:].decode("utf-8", errors="surrogateescape")
    return has_secret_crossing(left + right, len(left))


def _push_one(client: HubClient, rel: str, path: Path, offset: int,
              stats: dict, progress) -> int:
    size = path.stat().st_size
    if size < offset:
        # Locally shorter than what the hub consumed: the transcript was
        # rewritten, not appended to. Resend from the top.
        offset = 0
    elif size != offset and rel.split("/", 1)[0] in storage.WHOLE_FILE_SOURCES:
        # Not append-only: the old prefix may have changed too, so a tail
        # would graft new bytes onto stale ones.
        offset = 0
    if size == offset:
        return 0
    sent_total = 0
    with open(path, "rb") as fh:
        if offset > 0 and _secret_crosses_offset(fh, offset):
            # A previous interrupted upload stopped inside a format secret;
            # resending from zero overwrites the partial prefix on the hub and
            # redacts the whole secret locally before it leaves the machine.
            offset = 0
        fh.seek(offset)
        cursor = offset
        while True:
            piece = _read_chunk(fh, CHUNK_BYTES)
            if not piece:
                break
            text = piece.decode("utf-8", errors="surrogateescape")
            clean, hits = redact(text)
            stats["redacted"] += hits
            payload = clean.encode("utf-8", errors="surrogateescape")
            try:
                client.send(rel, cursor, payload, raw_len=len(piece))
            except _Conflict:
                # Someone else's copy of this member's history got there
                # first, or a previous run died mid-chunk. Restart the file.
                progress(f"resync: {rel}")
                return _resend_whole(client, rel, path, stats, progress)
            cursor += len(piece)
            sent_total += len(piece)
    stats["files"] += 1
    progress(f"sent {rel} (+{sent_total} B)")
    return sent_total


def _resend_whole(client: HubClient, rel: str, path: Path, stats: dict,
                  progress) -> int:
    sent_total = 0
    with open(path, "rb") as fh:
        cursor = 0
        while True:
            piece = _read_chunk(fh, CHUNK_BYTES)
            if not piece:
                break
            clean, hits = redact(piece.decode("utf-8", errors="surrogateescape"))
            stats["redacted"] += hits
            client.send(rel, cursor, clean.encode("utf-8", errors="surrogateescape"),
                        raw_len=len(piece))
            cursor += len(piece)
            sent_total += len(piece)
    stats["files"] += 1
    progress(f"resent {rel} ({sent_total} B)")
    return sent_total


def join(url: str, key: str, path: Path | None = None) -> HubConfig:
    """Store the enrollment and prove it works before claiming success."""
    cfg = HubConfig(url.rstrip("/"), key, consented=int(time.time()),
                    consent_version=CONSENT_VERSION)
    client = HubClient(cfg)
    try:                             # raises HubError on a bad key or URL
        cfg.scope = client.whoami().get("scope") or "member"
    except _NotFound:                # a hub older than /v1/whoami: members only
        client.manifest()
    cfg.save(path)
    return cfg
