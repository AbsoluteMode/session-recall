"""Fail-closed MCP surface for the counterfactual replay harness.

This module is deliberately separate from :mod:`session_recall.server`: a
replay handle owns a new FastMCP app, a pre-bound loopback socket, an immutable
query store, and an evaluator-only trace sink.  It never imports the
production global MCP object.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import hmac
from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
from pathlib import Path
import secrets
import socket
import stat
import threading
import time
from typing import Any, Callable
import weakref

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase
from mcp.types import CallToolResult, TextContent
from pydantic import ConfigDict
import uvicorn

from session_recall.models import Anchor, Turn
from session_recall.retrieve import Recall
from session_recall.timefmt import humanize_ts

from .bundle import ConditionLayout, verify_layout_hash
from .models import ManifestError, VirtualClock, canonical_json_bytes
from .recall_profile import (
    EmbeddingFingerprint,
    ExperimentQueryStore,
    FrozenRecallProfile,
    RerankerFingerprint,
    _require_preflight,
    open_query_only_profile,
    verify_profile_hash,
)
from .replay_core import LiteralReplay, ReplayToolRegistry, _thaw_json, build_replay_core


_HASH = __import__("re").compile(r"^[0-9a-f]{64}$")
_CURSOR = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_UUID = __import__("re").compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")
_PRIVATE = __import__("re").compile(r"(?:session[_ -]?id|native|uuid|root|secret|token|credential|password|apikey)", __import__("re").I)
_PATH = __import__("re").compile(r"(?:^|[\s\"'=(])(?:/[^\s\"']+|[A-Za-z]:\\[^\s\"']+|\\\\[^\s\"']+)")
_MAX_TEXT = 240
_MAX_QUERY = 4096
_MAX_LIMIT = 100
_HANDLE_CAPS: dict[str, "_ServiceCapability"] = {}
_SINK_CAPS: dict[str, tuple["ReplayTraceSink", int, int]] = {}
_RERANKER_CAPS: dict[str, tuple[object, str]] = {}
_SINK_LOCKS: dict[str, threading.Lock] = {}
_LIVE_SINKS: set[str] = set()
_LIVE_TRANSPORTS: weakref.WeakSet["_TransportReceipt"] = weakref.WeakSet()
_PREFLIGHT_SINKS: set[str] = set()


class _TransportReceipt:
    """An evaluator capability whose identity, not printable value, is trusted."""

    __slots__ = ("_nonce", "__weakref__")

    def __init__(self, nonce: str) -> None:
        self._nonce = nonce

    def __copy__(self) -> "_TransportReceipt":
        return type(self)(self._nonce)

    def __deepcopy__(self, memo: dict[int, object]) -> "_TransportReceipt":
        return type(self)(self._nonce)


@dataclass(frozen=True)
class _TransportSeal:
    """Canonical, immutable statement of everything a receipt authorizes."""

    digest: str
    values: bytes


@dataclass
class _PreflightDescriptor:
    """Fully built, socketless service state owned by an evaluator receipt."""

    layout: ConditionLayout
    profile: FrozenRecallProfile | None
    clock: VirtualClock
    embedder: object | None
    reranker: object | None
    reranker_receipt: object
    registry: ReplayToolRegistry
    sink: "ReplayTraceSink"
    host: str
    port: int
    delay_ms: int
    core: LiteralReplay
    store: ExperimentQueryStore | None
    tools: object | None
    app: FastMCP
    asgi: object
    catalog_sha256: str
    seal: _TransportSeal
    claimed: bool = False


_TRANSPORT_CAPS: weakref.WeakKeyDictionary[_TransportReceipt, _PreflightDescriptor] = weakref.WeakKeyDictionary()


def register_in_process_reranker_backend(backend: object) -> str:
    """Evaluator-only identity receipt for a non-none query reranker."""
    fingerprint = getattr(backend, "fingerprint", None)
    if type(fingerprint) is not RerankerFingerprint or fingerprint.backend_kind == "none":
        raise ManifestError("reranker receipt requires a concrete typed backend")
    receipt = secrets.token_urlsafe(32)
    _RERANKER_CAPS[receipt] = (backend, fingerprint.digest)
    return receipt


def _require_reranker_receipt(backend: object, expected: RerankerFingerprint, receipt: object) -> None:
    bound = _RERANKER_CAPS.get(receipt) if type(receipt) is str else None
    if (bound is None or bound[0] is not backend or bound[1] != expected.digest
            or getattr(backend, "fingerprint", None) is not expected):
        raise ManifestError("reranker receipt is not evaluator-issued")


def register_replay_transport(registry: ReplayToolRegistry, *, condition: str) -> object:
    """Retired names-only issuer; callers must preflight exact start inputs."""
    raise ManifestError("transport receipts require preflight_replay_transport")


def _require_transport_receipt(receipt: object) -> _PreflightDescriptor:
    bound = _TRANSPORT_CAPS.get(receipt) if type(receipt) is _TransportReceipt else None
    if bound is None or bound.claimed:
        raise ManifestError("transport receipt is not evaluator-issued or changed")
    return bound


class _PermissiveMcpArguments(ArgModelBase):
    """Do not let Pydantic render untrusted arguments in MCP errors.

    Exact validation is performed inside ``guarded`` after the SDK hands the
    complete mapping to the tool.  In particular, extra/missing/type-invalid
    arguments take the same traced/delayed error path as a backend failure.
    """
    model_config = ConfigDict(extra="allow")

    def model_dump_one_level(self) -> dict[str, Any]:
        return dict(self.__pydantic_extra__ or {})



def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "not-installed"


def _stamp(value: datetime) -> str:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise ManifestError("replay clock must be aware UTC")
    return value.isoformat().replace("+00:00", "Z")


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical(value: object, label: str) -> bytes:
    try:
        return canonical_json_bytes(value)
    except Exception as exc:  # canonical-json errors must not escape a tool
        raise ManifestError(f"invalid {label}") from exc


def _exact_int(value: object, label: str, *, minimum: int = 0, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ManifestError(f"invalid {label}")
    return value


def _safe_text(value: object, label: str, maximum: int = _MAX_QUERY) -> str:
    if type(value) is not str or not value or "\0" in value or len(value.encode("utf-8")) > maximum:
        raise ManifestError(f"invalid {label}")
    return value


def _safe_public_text(value: object, label: str, *, maximum: int = _MAX_TEXT) -> str:
    if type(value) is not str or "\0" in value:
        raise ManifestError(f"invalid {label}")
    if _UUID.search(value) or _PATH.search(value) or _PRIVATE.search(value):
        raise ManifestError("normalized replay result leaks private data")
    return value[:maximum]


def _validate_public(value: object) -> None:
    """Reject accidental raw transcript/provenance data at the model boundary."""
    if value is None or type(value) in {bool, int}:
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ManifestError("nonfinite normalized score")
        return
    if type(value) is str:
        _safe_public_text(value, "public text", maximum=4096)
        return
    if type(value) is list:
        for item in value:
            _validate_public(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or _PRIVATE.search(key):
                raise ManifestError("normalized replay result leaks private metadata")
            _validate_public(item)
        return
    raise ManifestError("malformed normalized replay result")


def _strict_json(path: Path, label: str) -> object:
    try:
        raw = _read_regular_snapshot(path)
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("BOM")
        def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = item
            return result
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                           parse_float=lambda _: (_ for _ in ()).throw(ValueError("float")),
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError("constant")))
        if _canonical(value, label) != raw:
            raise ValueError("noncanonical")
        return value
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ManifestError(f"invalid {label}") from exc


def _read_regular_snapshot(path: Path) -> bytes:
    """Consume a sealed member through one no-follow descriptor."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ManifestError("unsafe sealed profile member")
            blocks: list[bytes] = []
            while block := os.read(fd, 1024 * 1024):
                blocks.append(block)
            return b"".join(blocks)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ManifestError("sealed profile member changed") from exc


def _oracle_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate oracle key")
        value[key] = item
    return value


class ReplayTraceSink:
    """Evaluator-owned append-only canonical JSONL trace descriptor.

    The descriptor is opened once with ``O_EXCL|O_NOFOLLOW``.  The public tool
    code only receives this object; no model-visible path or trace handle is
    ever placed in an MCP response.
    """

    def __init__(self, path: Path, *, forbidden_roots: tuple[Path, ...] = ()) -> None:
        if not isinstance(path, Path):
            raise ManifestError("trace sink path must be a Path")
        parent = path.parent
        if path.name in {"", ".", ".."} or path.is_absolute() is False:
            raise ManifestError("trace sink path must be absolute")
        parent.mkdir(parents=True, exist_ok=True)
        try:
            parent_real = parent.resolve(strict=True)
        except OSError as exc:
            raise ManifestError("trace sink parent is unavailable") from exc
        if parent.is_symlink() or not parent_real.is_dir():
            raise ManifestError("trace sink parent is unsafe")
        for root in forbidden_roots:
            if not isinstance(root, Path):
                raise ManifestError("invalid trace forbidden root")
            try:
                if parent_real.is_relative_to(root.resolve(strict=False)):
                    raise ManifestError("trace sink is inside a replay root")
            except OSError as exc:
                raise ManifestError("trace sink root is unsafe") from exc
        try:
            parent_fd = os.open(parent_real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_APPEND,
                             0o600, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        except OSError as exc:
            raise ManifestError("trace sink must be a fresh safe regular file") from exc
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            os.close(fd)
            raise ManifestError("trace sink is not mode 0600")
        self._capability = secrets.token_urlsafe(32)
        self._closed = False
        _SINK_CAPS[self._capability] = (self, fd, info.st_ino)
        _SINK_LOCKS[self._capability] = threading.Lock()

    def _fd(self) -> int:
        cap = getattr(self, "_capability", None)
        receipt = _SINK_CAPS.get(cap) if type(cap) is str else None
        if receipt is None or receipt[0] is not self or self._closed is not False:
            raise ManifestError("trace sink capability is not evaluator-issued")
        info = os.fstat(receipt[1])
        if not stat.S_ISREG(info.st_mode) or info.st_ino != receipt[2]:
            raise ManifestError("trace sink descriptor changed")
        return receipt[1]

    def append(self, event: object) -> None:
        if type(event) is not dict:
            raise ManifestError("invalid replay trace event")
        required = {"start_ns", "end_ns", "compute_ns", "delay_ns", "enforced_delay_ns", "tool", "ok", "valid", "error_class", "public_bytes", "items", "public", "native"}
        if not required.issubset(event):
            raise ManifestError("invalid replay trace event")
        for key in ("start_ns", "end_ns", "compute_ns", "delay_ns", "enforced_delay_ns", "public_bytes", "items"):
            _exact_int(event[key], f"trace {key}")
        if event["end_ns"] < event["start_ns"] or event["compute_ns"] > event["end_ns"] - event["start_ns"]:
            raise ManifestError("invalid replay trace timing")
        if (type(event["tool"]) is not str or type(event["ok"]) is not bool or type(event["valid"]) is not bool
                or event["error_class"] is not None and type(event["error_class"]) is not str or type(event["native"]) is not dict):
            raise ManifestError("invalid replay trace event")
        _validate_public(event["public"])
        if len(_canonical(event["public"], "trace public payload")) != event["public_bytes"]:
            raise ManifestError("invalid replay trace public payload")
        payload = _canonical(event, "replay trace")
        data = len(payload).to_bytes(8, "big") + payload
        try:
            # A trace frame is a single evaluator record.  Holding this lock
            # through the complete write and fsync prevents two tool threads
            # from interleaving length prefixes and payloads.
            lock = _SINK_LOCKS.get(self._capability)
            if lock is None:
                raise OSError("missing trace lock")
            with lock:
                offset = 0
                while offset < len(data):
                    written = os.write(self._fd(), data[offset:])
                    if type(written) is not int or written <= 0:
                        raise OSError("partial trace write")
                    offset += written
                os.fsync(self._fd())
        except OSError as exc:
            raise ManifestError("trace append failed") from exc

    def close(self) -> None:
        cap = getattr(self, "_capability", None)
        receipt = _SINK_CAPS.pop(cap, None) if type(cap) is str else None
        if receipt is None:
            if self._closed:
                return
            raise ManifestError("trace sink capability is not evaluator-issued")
        self._closed = True
        _SINK_LOCKS.pop(cap, None)
        _LIVE_SINKS.discard(cap)
        try:
            os.fsync(receipt[1])
        finally:
            os.close(receipt[1])


class _RecordedReranker:
    def __init__(self, backend: object) -> None:
        self._backend = backend
        self.fingerprint = backend.fingerprint
        self.failed = False

    def rerank(self, query: str, passages: list[str], top_k: int) -> object:
        try:
            return self._backend.rerank(query, passages, top_k)
        except Exception:
            self.failed = True
            raise


class _RecordedEmbedder:
    def __init__(self, backend: object) -> None:
        self._backend = backend
        self.fingerprint = backend.fingerprint
        self.failed = False

    def embed_query(self, query: str) -> list[float]:
        try:
            result = self._backend.embed_query(query)
            if (type(result) is not list or len(result) != self.fingerprint.dimension
                    or any(type(v) not in {int, float} or not math.isfinite(v) for v in result)):
                raise ManifestError("query embedding has invalid dimension or values")
            return result
        except Exception:
            self.failed = True
            raise


class _PublicMap:
    """Private native-to-admitted public mapping built from sealed membership."""

    def __init__(self, profile: FrozenRecallProfile, store: ExperimentQueryStore) -> None:
        payload = _strict_json(profile.service_root / "MEMBERSHIP.json", "profile membership")
        if type(payload) is not dict or set(payload) != {"schema_version", "chunks"} or payload["schema_version"] != 1 or type(payload["chunks"]) is not list:
            raise ManifestError("invalid profile membership")
        by_chunk: dict[int, tuple[str, str]] = {}
        for item in payload["chunks"]:
            if type(item) is not dict or set(item) != {"chunk_id", "content_sha256", "evidence_id", "cursor", "source_record_sha256"}:
                raise ManifestError("invalid profile membership")
            cid = _exact_int(item["chunk_id"], "membership chunk", minimum=1)
            evidence, cursor, digest, records = item["evidence_id"], item["cursor"], item["content_sha256"], item["source_record_sha256"]
            if (type(evidence) is not str or not _CURSOR.fullmatch(evidence) or type(cursor) is not str or not _CURSOR.fullmatch(cursor)
                    or type(digest) is not str or not _HASH.fullmatch(digest) or type(records) is not list or not records
                    or any(type(value) is not str or not _HASH.fullmatch(value) for value in records) or cid in by_chunk):
                raise ManifestError("invalid profile membership")
            by_chunk[cid] = (evidence, cursor)
        lineage = _strict_json(profile.service_root / "LINEAGE.json", "sealed profile lineage")
        if (type(lineage) is not dict or set(lineage) != {"schema_version", "corpus_lineage_sha256", "records"}
                or lineage["schema_version"] != 1 or lineage["corpus_lineage_sha256"] != profile.corpus_lineage_sha256
                or type(lineage["records"]) is not list or not lineage["records"]):
            raise ManifestError("sealed profile lineage is invalid")
        complete: dict[str, tuple[str, str, str]] = {}
        # Maps retain the exact sealed public text and RFC3339 instant.  The
        # SQLite index only stores integer seconds, which is insufficient for
        # causal admission or for rendering a fractional source timestamp.
        lineage_native: dict[tuple[str, str, str], tuple[str, str, str, datetime, str]] = {}
        public_records: dict[str, tuple[str, str, str, datetime, str, tuple[str, str, str]]] = {}
        for record in lineage["records"]:
            if type(record) is not dict or set(record) != {"cursor", "artifact_id", "evidence_id", "source_adapter", "byte_offset", "byte_length", "record_sha256", "native"}:
                raise ManifestError("sealed profile lineage record is invalid")
            cursor = record["cursor"]
            if (type(cursor) is not str or not _CURSOR.fullmatch(cursor) or cursor in complete
                    or type(record["evidence_id"]) is not str or not _CURSOR.fullmatch(record["evidence_id"])
                    or record["source_adapter"] not in {"claude-jsonl-v1", "codex-jsonl-v1"}
                    or any(type(record[name]) is not int or record[name] < 0 for name in ("byte_offset", "byte_length"))
                    or type(record["record_sha256"]) is not str or not _HASH.fullmatch(record["record_sha256"])):
                raise ManifestError("sealed profile lineage record is invalid")
            complete[cursor] = (record["evidence_id"], record["source_adapter"], record["record_sha256"])
            native = record["native"]
            if type(native) is not dict or type(native.get("navigable")) is not bool:
                raise ManifestError("sealed profile native lineage record is invalid")
            if not native["navigable"]:
                # Native metadata is deliberately retained as a complete
                # lineage member, but has no model-visible navigation surface
                # and no native identifier/content in the service artifact.
                if set(native) != {"navigable"}:
                    raise ManifestError("sealed metadata lineage record is invalid")
                continue
            if (set(native) != {"navigable", "source", "session_id", "uuid", "role", "content", "content_sha256", "occurred_at", "turn_index"}
                    or native["source"] not in {"claude", "codex"} or native["role"] not in {"user", "assistant", "tool"}
                    or any(type(native[name]) is not str or not native[name] for name in ("session_id", "uuid", "content", "content_sha256", "occurred_at"))
                    or not _HASH.fullmatch(native["content_sha256"])
                    or _sha(native["content"].encode("utf-8")) != native["content_sha256"]
                    or type(native["turn_index"]) is not int or native["turn_index"] < 0):
                raise ManifestError("sealed profile native lineage record is invalid")
            try: occurred = datetime.fromisoformat(native["occurred_at"].replace("Z", "+00:00"))
            except ValueError as exc: raise ManifestError("sealed profile native lineage time is invalid") from exc
            if occurred.tzinfo is None or occurred.utcoffset() != UTC.utcoffset(occurred) or occurred >= profile.t0:
                raise ManifestError("sealed profile native lineage is post-T0")
            key = (native["source"], native["session_id"], native["uuid"])
            mapped = (record["evidence_id"], cursor, native["role"], occurred, native["content"])
            if key in lineage_native:
                raise ManifestError("duplicate native complete lineage identity")
            lineage_native[key] = mapped
            public_records[cursor] = (record["evidence_id"], native["source"], native["role"], occurred, native["content"], key)
        if any(cursor not in complete or complete[cursor][0] != evidence for evidence, cursor in by_chunk.values()):
            raise ManifestError("profile membership is not a subset of complete lineage")
        self._complete = complete
        native: dict[tuple[str, str, str], tuple[str, str, str, datetime, str]] = dict(lineage_native)
        try:
            rows = store.db.execute("SELECT id, source, session_id, uuid, role, text, ts FROM chunks ORDER BY id").fetchall()
        except Exception as exc:
            raise ManifestError("sealed query profile has no chunk mapping") from exc
        if len(rows) != len(by_chunk):
            raise ManifestError("profile membership does not cover query chunks")
        for row in rows:
            if type(row) is not tuple or len(row) != 7:
                raise ManifestError("malformed query chunk")
            cid, source, sid, uuid, role, text, ts = row
            if cid not in by_chunk or source not in {"claude", "codex"} or not all(type(v) is str and v for v in (sid, uuid, role, text)) or type(ts) is not int:
                raise ManifestError("malformed query chunk")
            if ts > int(profile.t0.timestamp()):
                raise ManifestError("post-T0 query chunk")
            key = (source, sid, uuid)
            old_lineage = native.get(key)
            if old_lineage is None:
                raise ManifestError("indexed native result is absent from complete sealed lineage")
            if (old_lineage[0], old_lineage[1], old_lineage[2]) != (*by_chunk[cid], role):
                raise ManifestError("indexed native transcript mapping changed")
            # The index's second-resolution timestamp may not replace the
            # exact sealed event time; it can only agree on its floor.
            if int(old_lineage[3].timestamp()) != ts or _sha(text.encode("utf-8")) != _sha(old_lineage[4].encode("utf-8")):
                raise ManifestError("indexed native content or time changed")
            admitted = old_lineage
            old = native.setdefault(key, admitted)
            if old != admitted:
                raise ManifestError("ambiguous native transcript mapping")
        # A transcript event may yield several indexed chunks.  That is safe
        # only when all of them resolve to exactly the same sealed public
        # evidence/cursor; a second public answer for one native event is not.
        self._native = native
        self._cursor = {cursor: (source, sid, uuid) for (source, sid, uuid), (_evidence, cursor, _role, _time, _content) in native.items()}
        if len(self._cursor) != len(native):
            raise ManifestError("ambiguous public record cursor")
        self._public = public_records

    def resolve(self, source: object, sid: object, uuid: object) -> tuple[str, str, str, datetime, str]:
        if type(source) is not str or type(sid) is not str or type(uuid) is not str:
            raise ManifestError("malformed native result")
        item = self._native.get((source, sid, uuid))
        if item is None:
            raise ManifestError("native result is not admitted")
        return item

    def native_for_cursor(self, cursor: object) -> tuple[str, str, str]:
        if type(cursor) is not str or cursor not in self._cursor:
            raise ManifestError("unknown replay record cursor")
        return self._cursor[cursor]

    def public_for_cursor(self, cursor: object) -> tuple[str, str, str, datetime, str, tuple[str, str, str]]:
        if type(cursor) is not str or cursor not in self._public:
            raise ManifestError("unknown replay record cursor")
        return self._public[cursor]

    def session_records(self, source: str, sid: str) -> list[tuple[str, str, str, datetime, str, tuple[str, str, str]]]:
        return sorted((value for value in self._public.values() if value[5][:2] == (source, sid)),
                      key=lambda value: (value[3], value[0], value[5][2]))


class NormalizedRecallTools:
    """R2 wrapper that fails if production Recall would degrade to literal FTS."""

    def __init__(self, profile: FrozenRecallProfile, store: ExperimentQueryStore,
                 clock: VirtualClock, query_embedder: object, query_reranker: object | None = None,
                 query_reranker_receipt: object = None) -> None:
        if type(profile) is not FrozenRecallProfile or profile.condition != "R2" or not verify_profile_hash(profile):
            raise ManifestError("R2 requires a sealed verified R2 profile")
        if type(clock) is not VirtualClock or clock.now != profile.t0:
            raise ManifestError("replay clock does not match profile T0")
        if type(store) is not ExperimentQueryStore or store.profile is not profile:
            raise ManifestError("R2 query store does not match profile")
        fingerprint = getattr(query_embedder, "fingerprint", None)
        if type(fingerprint) is not EmbeddingFingerprint or fingerprint != profile.embedding_fingerprint:
            raise ManifestError("R2 query embedder fingerprint mismatch")
        _require_preflight(query_embedder, profile.settings)
        if profile.reranker_fingerprint.backend_kind == "none":
            if query_reranker is not None:
                raise ManifestError("R2 none reranker must not receive a backend")
        elif query_reranker is None or getattr(query_reranker, "fingerprint", None) != profile.reranker_fingerprint:
            raise ManifestError("R2 query reranker fingerprint mismatch")
        else:
            _require_reranker_receipt(query_reranker, profile.reranker_fingerprint, query_reranker_receipt)
        self.profile = profile
        self.clock = clock
        self._map = _PublicMap(profile, store)
        self._embedder = _RecordedEmbedder(query_embedder)
        self._reranker = _RecordedReranker(query_reranker) if query_reranker is not None else None
        self._recall = Recall(store, self._embedder, self._reranker)
        self._sessions: dict[str, tuple[str, str]] = {}
        self._key = secrets.token_bytes(32)

    def _item(self, anchor: Anchor) -> dict[str, object]:
        evidence, cursor, role, occurred, content = self._map.resolve(anchor.source, anchor.session_id, anchor.uuid)
        if anchor.when != int(occurred.timestamp()) or anchor.role != role:
            raise ManifestError("native search result does not match sealed mapping")
        snippet = _safe_public_text(anchor.snippet, "search snippet")
        if snippet not in content:
            raise ManifestError("native search snippet is not a sealed-content substring")
        score = anchor.score
        if score is None:
            score = 0.0
        if type(score) not in {int, float} or not math.isfinite(score):
            raise ManifestError("invalid normalized score")
        return {"evidence_id": evidence, "cursor": cursor, "source": anchor.source,
                "role": role, "snippet": snippet, "occurred_at": _stamp(occurred),
                "when_human": humanize_ts(int(occurred.timestamp()), int(self.clock.now.timestamp())), "score": float(score)}

    def _turn(self, source: str, sid: str, turn: Turn) -> dict[str, object]:
        if type(turn) is not Turn or type(turn.raw) is not dict:
            raise ManifestError("malformed native replay turn")
        uuid = turn.raw.get("uuid")
        evidence, cursor, role, occurred, content = self._map.resolve(source, sid, uuid)
        if turn.role != role or turn.content != content:
            raise ManifestError("native turn role is not admitted")
        return {"evidence_id": evidence, "cursor": cursor, "source": source, "role": role,
                "snippet": _safe_public_text(content, "turn content"),
                "occurred_at": _stamp(occurred),
                "when_human": humanize_ts(int(occurred.timestamp()), int(self.clock.now.timestamp())), "score": 1.0}

    def search(self, query: object, limit: object = 10) -> list[dict[str, object]]:
        query = _safe_text(query, "search query")
        limit = _exact_int(limit, "search limit", minimum=1, maximum=_MAX_LIMIT)
        hits = self._recall.recall_search(query, k=limit, candidates=max(limit, 100), end_ts=int(self.clock.now.timestamp()))
        if self._embedder.failed or (self._reranker is not None and self._reranker.failed) or getattr(hits, "degraded", None) is not None:
            raise ManifestError("R2 backend degraded during query")
        result = [self._item(item) for item in hits]
        # Complete lineage may contain admitted text that the production
        # extractor intentionally did not index.  It remains navigable via a
        # deterministic sealed-content match, never an unsealed fallback.
        seen = {item["cursor"] for item in result}
        for record in sorted(self._map._public.values(), key=lambda item: (item[3], item[0])):
            if query in record[4] and self._map.resolve(*record[5])[1] not in seen:
                result.append(self._sealed_turn(record)); seen.add(self._map.resolve(*record[5])[1])
                if len(result) >= limit:
                    break
        _validate_public(result)
        return result

    def expand(self, cursor: object, before: object = 2, after: object = 2) -> list[dict[str, object]]:
        before = _exact_int(before, "expand before", maximum=20)
        after = _exact_int(after, "expand after", maximum=20)
        source, sid, _uuid = self._map.native_for_cursor(cursor)
        selected = self._map.session_records(source, sid)
        current = next(index for index, item in enumerate(selected) if item[5][2] == _uuid)
        result = [self._sealed_turn(item) for item in selected[max(0, current-before):current+after+1]]
        _validate_public(result)
        return result

    def step(self, cursor: object, direction: object, count: object = 1) -> list[dict[str, object]]:
        if direction not in {"next", "prev"}:
            raise ManifestError("invalid step direction")
        count = _exact_int(count, "step count", maximum=20)
        source, sid, uuid = self._map.native_for_cursor(cursor)
        selected = self._map.session_records(source, sid)
        current = next(index for index, item in enumerate(selected) if item[5][2] == uuid)
        target = current + count if direction == "next" else current - count
        result = [] if target < 0 or target >= len(selected) else [self._sealed_turn(selected[target])]
        _validate_public(result)
        return result

    def grep(self, query: object, limit: object = 10) -> list[dict[str, object]]:
        query = _safe_text(query, "grep query")
        limit = _exact_int(limit, "grep limit", minimum=1, maximum=_MAX_LIMIT)
        result = [self._item(item) for item in self._recall.grep(query, limit=limit, end_ts=int(self.clock.now.timestamp()))]
        seen = {item["cursor"] for item in result}
        for record in sorted(self._map._public.values(), key=lambda item: (item[3], item[0])):
            cursor = self._map.resolve(*record[5])[1]
            if query in record[4] and cursor not in seen:
                result.append(self._sealed_turn(record)); seen.add(cursor)
                if len(result) >= limit:
                    break
        _validate_public(result)
        return result

    def recent_sessions(self, limit: object = 10) -> list[dict[str, object]]:
        limit = _exact_int(limit, "recent-session limit", minimum=1, maximum=_MAX_LIMIT)
        grouped: dict[tuple[str, str], list[tuple[str, str, str, datetime, str, tuple[str, str, str]]]] = {}
        for record in self._map._public.values():
            grouped.setdefault(record[5][:2], []).append(record)
        result: list[dict[str, object]] = []
        ordered = sorted(grouped.items(), key=lambda item: max(record[3] for record in item[1]), reverse=True)
        for (source, sid), records in ordered[:limit]:
            records = sorted(records, key=lambda record: (record[3], record[0], record[5][2]))
            ref = self._session_ref(source, sid)
            last = records[-1][3]
            result.append({"session_ref": ref, "source": source, "turns": len(records),
                           "occurred_at": _stamp(last),
                           "when_human": humanize_ts(int(last.timestamp()), int(self.clock.now.timestamp())),
                           "label": _safe_public_text(records[-1][4], "session label")})
        _validate_public(result)
        return result

    def _sealed_turn(self, item: tuple[str, str, str, datetime, str, tuple[str, str, str]]) -> dict[str, object]:
        evidence, source, role, occurred, content, key = item
        return {"evidence_id": evidence, "cursor": self._map.resolve(*key)[1], "source": source,
                "role": role, "snippet": _safe_public_text(content, "sealed turn content"),
                "occurred_at": _stamp(occurred),
                "when_human": humanize_ts(int(occurred.timestamp()), int(self.clock.now.timestamp())), "score": 1.0}

    def _session_ref(self, source: str, sid: str) -> str:
        token = "s_" + base64.urlsafe_b64encode(hmac.new(self._key, f"{source}\0{sid}".encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        self._sessions[token] = (source, sid)
        return token

    def evaluator_provenance(self, result: object) -> dict[str, object]:
        """Evaluator-only native identity for every emitted evidence result."""
        found: list[dict[str, str]] = []
        values = result if type(result) is list else [result]
        for value in values:
            if type(value) is not dict or type(value.get("cursor")) is not str:
                continue
            source, sid, uuid = self._map.native_for_cursor(value["cursor"])
            found.append({"source": source, "session_id": sid, "uuid": uuid})
        return {"provenance": found}


class OracleExactTools:
    """Exact deterministic wrapper.  Oracle profiles intentionally have no vec DB."""

    def __init__(self, profile: FrozenRecallProfile, store: ExperimentQueryStore, clock: VirtualClock) -> None:
        if type(profile) is not FrozenRecallProfile or profile.condition != "oracle" or not verify_profile_hash(profile):
            raise ManifestError("oracle requires a sealed verified exact profile")
        if type(clock) is not VirtualClock or type(store) is not ExperimentQueryStore:
            raise ManifestError("oracle received malformed public objects")
        if profile.vector_dimension is not None or profile.embedding_fingerprint is not None or clock.now != profile.t0:
            raise ManifestError("oracle backend is not exact-only")
        if store.profile is not profile:
            raise ManifestError("oracle query store does not match profile")
        self.profile, self.clock, self._store = profile, clock, store
        self._key = secrets.token_bytes(32)
        self._records = self._load_records()

    def _load_records(self) -> tuple[dict[str, object], ...]:
        try:
            rows = self._store.db.execute("SELECT path, evidence_id, sha256 FROM exact_sources ORDER BY path").fetchall()
        except Exception as exc:
            raise ManifestError("oracle exact source map is unavailable") from exc
        records: list[dict[str, object]] = []
        seen: set[str] = set()
        for path, evidence, digest in rows:
            if type(path) is not str or type(evidence) is not str or type(digest) is not str or not _HASH.fullmatch(digest):
                raise ManifestError("malformed oracle exact source")
            try:
                data = Path(path).read_bytes()
            except OSError as exc:
                raise ManifestError("oracle exact source changed") from exc
            if _sha(data) != digest or not data.endswith(b"\n"):
                raise ManifestError("oracle exact source hash changed")
            for ordinal, line in enumerate(data.splitlines()):
                if not line:
                    continue
                try:
                    value = json.loads(line.decode("utf-8"), object_pairs_hook=lambda pairs: _oracle_object(pairs))
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    raise ManifestError("oracle exact source is malformed") from exc
                required = {"schema_version", "evidence_id", "cursor", "session_ref", "source", "role", "content", "occurred_at", "turn_index"}
                if type(value) is not dict or set(value) != required or value["schema_version"] != 1 or value["evidence_id"] != evidence:
                    raise ManifestError("oracle exact record schema is invalid")
                if (value["source"] not in {"claude", "codex"} or value["role"] not in {"user", "assistant", "tool"}
                        or any(type(value[name]) is not str or not value[name] for name in ("cursor", "session_ref", "content", "occurred_at"))
                        or type(value["turn_index"]) is not int or value["turn_index"] < 0):
                    raise ManifestError("oracle exact record types are invalid")
                try: occurred = datetime.fromisoformat(value["occurred_at"].replace("Z", "+00:00"))
                except ValueError as exc: raise ManifestError("oracle exact time is invalid") from exc
                if (occurred.tzinfo is None or occurred.utcoffset() != UTC.utcoffset(occurred)
                        or occurred >= self.clock.now or value["cursor"] in seen):
                    raise ManifestError("oracle exact record is post-T0 or ambiguous")
                seen.add(value["cursor"])
                records.append({"evidence_id": evidence, "cursor": value["cursor"], "_native_session": value["session_ref"],
                                "source": value["source"], "role": value["role"], "snippet": _safe_public_text(value["content"], "oracle content"),
                                "occurred_at": _stamp(occurred.astimezone(UTC)),
                                "when_human": humanize_ts(int(occurred.timestamp()), int(self.clock.now.timestamp())), "score": 1.0,
                                "_content": value["content"], "_ordinal": ordinal, "_turn_index": value["turn_index"]})
        return tuple(sorted(records, key=lambda item: (item["occurred_at"], item["_native_session"], item["_turn_index"])))

    def _cursor(self, evidence: str, ordinal: int) -> str:
        payload = f"{evidence}:{ordinal}".encode("utf-8")
        return "o_" + base64.urlsafe_b64encode(hmac.new(self._key, payload, hashlib.sha256).digest()[:18]).decode("ascii").rstrip("=")

    @staticmethod
    def _public(record: dict[str, object]) -> dict[str, object]:
        return {key: value for key, value in record.items() if not key.startswith("_") and key != "session_ref"}

    def _find(self, cursor: object) -> dict[str, object]:
        if type(cursor) is not str:
            raise ManifestError("unknown replay record cursor")
        for record in self._records:
            if hmac.compare_digest(cursor, record["cursor"]):
                return record
        raise ManifestError("unknown replay record cursor")

    def search(self, query: object, limit: object = 10) -> list[dict[str, object]]:
        query = _safe_text(query, "search query")
        limit = _exact_int(limit, "search limit", minimum=1, maximum=_MAX_LIMIT)
        return [self._public(item) for item in self._records if query in item["_content"]][:limit]

    def grep(self, query: object, limit: object = 10) -> list[dict[str, object]]:
        return self.search(query, limit)

    def expand(self, cursor: object, before: object = 2, after: object = 2) -> list[dict[str, object]]:
        before = _exact_int(before, "expand before", maximum=20); after = _exact_int(after, "expand after", maximum=20)
        current = self._find(cursor); session = (current["source"], current["_native_session"])
        records = [item for item in self._records if (item["source"], item["_native_session"]) == session]
        pos = records.index(current)
        return [self._public(item) for item in records[max(0, pos-before):pos+after+1]]

    def step(self, cursor: object, direction: object, count: object = 1) -> list[dict[str, object]]:
        if direction not in {"next", "prev"}: raise ManifestError("invalid step direction")
        count = _exact_int(count, "step count", maximum=20); current = self._find(cursor)
        session = (current["source"], current["_native_session"])
        records = [item for item in self._records if (item["source"], item["_native_session"]) == session]; pos = records.index(current)
        pos = pos + count if direction == "next" else pos - count
        return [] if pos < 0 or pos >= len(records) else [self._public(records[pos])]

    def recent_sessions(self, limit: object = 10) -> list[dict[str, object]]:
        limit = _exact_int(limit, "recent-session limit", minimum=1, maximum=_MAX_LIMIT)
        groups: dict[tuple[str, str], list[dict[str, object]]] = {}
        for item in self._records:
            groups.setdefault((item["source"], item["_native_session"]), []).append(item)
        out: list[dict[str, object]] = []
        for (source, native), records in sorted(groups.items(), key=lambda pair: pair[1][-1]["occurred_at"], reverse=True)[:limit]:
            ref = "s_" + base64.urlsafe_b64encode(hmac.new(self._key, f"{source}\0{native}".encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
            last = records[-1]
            out.append({"session_ref": ref, "source": source, "turns": len(records),
                        "occurred_at": last["occurred_at"], "when_human": last["when_human"], "label": last["snippet"]})
        _validate_public(out)
        return out

    def evaluator_provenance(self, result: object) -> dict[str, object]:
        found: list[dict[str, str]] = []
        values = result if type(result) is list else [result]
        for value in values:
            if type(value) is not dict or type(value.get("cursor")) is not str:
                continue
            record = self._find(value["cursor"])
            found.append({"source": str(record["source"]), "session_id": str(record["_native_session"]),
                          "cursor": str(record["cursor"])})
        return {"provenance": found}


@dataclass
class _ServiceLifecycle:
    """Serialize attestation with the irreversible stop transition."""

    lock: threading.RLock = field(default_factory=threading.RLock)
    teardown_lock: threading.Lock = field(default_factory=threading.Lock)
    stopping: bool = False


@dataclass(frozen=True)
class _UvicornDispatchSeal:
    """References Uvicorn consults to select an ASGI request dispatcher."""

    config: object
    configured_app: object
    loaded_app: object
    loaded_app_chain: tuple[object, ...]
    loaded: bool
    factory: bool
    interface: object
    proxy_headers: bool
    lifespan: object
    lifespan_config: object
    http_protocol_class: object
    ws_protocol_class: object


@dataclass(frozen=True)
class _ServiceState:
    layout: ConditionLayout
    profile: FrozenRecallProfile | None
    clock: VirtualClock
    registry_digest: str
    schema_sha256: str
    url: str
    port: int
    server: uvicorn.Server
    sock: socket.socket
    thread: threading.Thread
    core: LiteralReplay
    store: ExperimentQueryStore | None
    sink: ReplayTraceSink
    ready: bool
    transport_versions: dict[str, str]
    transport_receipt: _TransportReceipt


@dataclass(frozen=True)
class _ServiceCapability:
    """Evaluator-owned mutable-lifecycle and dispatch authority."""

    handle_ref: weakref.ReferenceType["ReplayServiceHandle"]
    state: _ServiceState
    lifecycle: _ServiceLifecycle
    dispatch_seal: _UvicornDispatchSeal


@dataclass(frozen=True)
class ReplayServiceAttestation:
    """Path-free public binding statement for one live replay service.

    This is deliberately a value object rather than a second capability.  Its
    fields are the manifest-level identity needed by the evaluator's runner;
    it does not disclose replay roots, trace locations, native mappings, or
    any issuer receipt.
    """

    condition: str
    case_id: str
    t0: str
    lock_sha256: str
    manifest_sha256: str
    layout_seal_sha256: str
    profile_sha256: str | None
    registry_digest: str
    catalog_sha256: str
    url: str


class ReplayServiceHandle:
    def __init__(self, state: _ServiceState, lifecycle: _ServiceLifecycle,
                 dispatch_seal: _UvicornDispatchSeal) -> None:
        self._capability = secrets.token_urlsafe(32)
        self.url, self.port, self.ready = state.url, state.port, state.ready
        self.tool_schema_sha256, self.registry_digest = state.schema_sha256, state.registry_digest
        self.transport_versions = dict(state.transport_versions)
        self._stopped = False
        _HANDLE_CAPS[self._capability] = _ServiceCapability(weakref.ref(self), state, lifecycle, dispatch_seal)
        self._finalizer = weakref.finalize(self, _abandon_replay_service, self._capability)

    def _state(self) -> _ServiceState:
        receipt = _HANDLE_CAPS.get(getattr(self, "_capability", None))
        if receipt is None or receipt.handle_ref() is not self or self._stopped:
            raise ManifestError("replay service handle is not live")
        state = receipt.state
        if (self.url != state.url or self.port != state.port or self.ready is not state.ready
                or self.tool_schema_sha256 != state.schema_sha256 or self.registry_digest != state.registry_digest
                or self.transport_versions != state.transport_versions):
            raise ManifestError("replay service handle mirror changed")
        return state

    def __enter__(self) -> "ReplayServiceHandle": self._state(); return self
    def __exit__(self, *_: object) -> bool: self.stop(); return False

    def stop(self) -> None:
        cap = getattr(self, "_capability", None)
        if type(cap) is not str:
            raise ManifestError("replay service handle is not evaluator-issued")
        receipt = _HANDLE_CAPS.get(cap)
        if receipt is None:
            if self._stopped: return
            raise ManifestError("replay service handle is not evaluator-issued")
        if receipt.handle_ref() is not self:
            raise ManifestError("replay service handle is not evaluator-issued")
        _stop_replay_service(cap, self)
        self._stopped = True
        self._finalizer.detach()


def attest_replay_service(service: ReplayServiceHandle, layout: ConditionLayout,
                          profile_or_none: FrozenRecallProfile | None) -> ReplayServiceAttestation:
    """Prove that ``service`` is the exact evaluator-issued live binding.

    A caller cannot substitute an equivalently-shaped layout, profile, or
    handle: the retained evaluator capabilities bind object identity in
    addition to re-verifying every seal and the in-process transport seal.
    """
    try:
        # ``isinstance`` would admit a subclass with attacker-controlled
        # lifecycle methods or mirrors.  The handle registry is identity based.
        if type(service) is not ReplayServiceHandle or type(layout) is not ConditionLayout:
            raise ManifestError("replay service binding is not evaluator-issued")
        if profile_or_none is not None and type(profile_or_none) is not FrozenRecallProfile:
            raise ManifestError("replay service binding is not evaluator-issued")
        preliminary = service._state()
        capability = _HANDLE_CAPS.get(service._capability)
        if (type(preliminary) is not _ServiceState or type(capability) is not _ServiceCapability
                or capability.handle_ref() is not service or capability.state is not preliminary):
            raise ManifestError("replay service binding is not evaluator-issued")
        # The lifecycle transition only holds this lock to mark the service as
        # stopping.  It releases before its bounded join, so attestation never
        # waits on teardown while still guaranteeing an all-or-nothing result.
        with capability.lifecycle.lock:
            if capability.lifecycle.stopping:
                raise ManifestError("replay service handle is not live")
            state = service._state()
            if _HANDLE_CAPS.get(service._capability) is not capability or state is not preliminary:
                raise ManifestError("replay service binding is not evaluator-issued")
            return _attest_live_replay_service(state, capability, layout, profile_or_none)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError("invalid replay service binding") from exc


def _attest_live_replay_service(state: _ServiceState, capability: _ServiceCapability, layout: ConditionLayout,
                                profile_or_none: FrozenRecallProfile | None) -> ReplayServiceAttestation:
    """Validate an exact live state while its lifecycle lock is held."""
    if state.layout is not layout or state.profile is not profile_or_none:
        raise ManifestError("replay service binding is not evaluator-issued")
    if not verify_layout_hash(layout) or (profile_or_none is not None and not verify_profile_hash(profile_or_none)):
        raise ManifestError("replay service binding seal changed")
    if type(state.clock) is not VirtualClock or state.clock.now != layout.t0:
        raise ManifestError("replay service binding T0 changed")
    if (profile_or_none is None and layout.profile_hash is not None) or (
            profile_or_none is not None and (
                profile_or_none.layout is not layout or profile_or_none.condition != layout.condition
                or profile_or_none.case_id != layout.case_id or profile_or_none.t0 != layout.t0
                or layout.profile_hash != profile_or_none.profile_sha256)):
        raise ManifestError("replay service binding profile changed")

    receipt = state.transport_receipt
    descriptor = _TRANSPORT_CAPS.get(receipt) if type(receipt) is _TransportReceipt else None
    if (descriptor is None or type(descriptor) is not _PreflightDescriptor or descriptor.claimed is not True
            or receipt not in _LIVE_TRANSPORTS or descriptor.layout is not layout
            or descriptor.profile is not profile_or_none or descriptor.clock.now != state.clock.now
            or descriptor.sink is not state.sink):
        raise ManifestError("replay service transport is not evaluator-owned")
    if type(descriptor.registry) is not ReplayToolRegistry:
        raise ManifestError("replay service registry changed")
    descriptor.registry._validate_locked()
    _validate_start_arguments(layout, profile_or_none, state.clock, descriptor.embedder,
                              descriptor.reranker, descriptor.registry, descriptor.sink,
                              descriptor.host, descriptor.port)
    descriptor.sink._fd()
    if state.sink._capability not in _LIVE_SINKS:
        raise ManifestError("replay service transport ownership changed")
    _verify_live_uvicorn_dispatch(state, descriptor, capability.dispatch_seal)

    if (state.ready is not True or state.server.should_exit or state.server.force_exit
            or not state.thread.is_alive() or type(state.port) is not int
            or not 1 <= state.port <= 65535
            or state.url != f"http://127.0.0.1:{state.port}/mcp"):
        raise ManifestError("replay service loopback readiness changed")
    bound = state.sock.getsockname()
    if (type(bound) is not tuple or len(bound) != 2 or bound[0] != "127.0.0.1"
            or bound[1] != state.port or state.sock.fileno() < 0):
        raise ManifestError("replay service loopback binding changed")
    if (state.registry_digest != descriptor.registry.digest.sha256
            or type(state.schema_sha256) is not str or not _HASH.fullmatch(state.schema_sha256)
            or state.schema_sha256 != descriptor.catalog_sha256):
        raise ManifestError("replay service manifest changed")
    current_seal = _transport_seal(layout, profile_or_none, state.clock, descriptor.embedder,
        descriptor.reranker, descriptor.reranker_receipt, descriptor.registry, descriptor.host,
        descriptor.port, descriptor.delay_ms, descriptor.app, descriptor.catalog_sha256)
    if current_seal != descriptor.seal:
        raise ManifestError("replay service transport seal changed")

    attestation = ReplayServiceAttestation(
        condition=layout.condition, case_id=layout.case_id, t0=_stamp(layout.t0),
        lock_sha256=layout.lock_sha256, manifest_sha256=layout.manifest_sha256,
        layout_seal_sha256=layout.seal_sha256, profile_sha256=(
            profile_or_none.profile_sha256 if profile_or_none is not None else None),
        registry_digest=state.registry_digest, catalog_sha256=state.schema_sha256, url=state.url,
    )
    # This is the attestation linearization point.  Recheck the evaluator
    # roots after every fallible seal operation so a mutation while the first
    # check ran cannot produce a stale result.
    _verify_live_transport_ownership(state, descriptor, layout, profile_or_none)
    _verify_live_uvicorn_dispatch(state, descriptor, capability.dispatch_seal)
    if capability.lifecycle.stopping:
        raise ManifestError("replay service handle is not live")
    return attestation


def _seal_live_uvicorn_dispatch(server: uvicorn.Server, expected_asgi: object) -> _UvicornDispatchSeal:
    """Capture Uvicorn's post-startup dispatcher references by identity."""
    config = server.config
    lifespan = server.lifespan
    chain = _asgi_dispatch_chain(config.loaded_app)
    seal = _UvicornDispatchSeal(config, config.app, config.loaded_app, chain, config.loaded,
                                config.factory, config.interface, config.proxy_headers, lifespan,
                                getattr(lifespan, "config", None), config.http_protocol_class,
                                config.ws_protocol_class)
    if (seal.configured_app is not expected_asgi or not chain or chain[-1] is not expected_asgi
            or seal.loaded is not True
                or seal.lifespan_config is not config):
        raise ManifestError("replay service dispatch is not the preflight ASGI app")
    return seal


def _verify_live_uvicorn_dispatch(state: _ServiceState, descriptor: _PreflightDescriptor,
                                  seal: _UvicornDispatchSeal) -> None:
    if type(seal) is not _UvicornDispatchSeal or state.server.config is not seal.config:
        raise ManifestError("replay service dispatch changed")
    config = seal.config
    if (config.app is not seal.configured_app or config.loaded_app is not seal.loaded_app
            or seal.configured_app is not descriptor.asgi
            or not seal.loaded_app_chain or seal.loaded_app_chain[-1] is not descriptor.asgi
            or _asgi_dispatch_chain(config.loaded_app) != seal.loaded_app_chain
            or config.loaded is not seal.loaded or config.factory is not seal.factory
            or config.interface != seal.interface or config.proxy_headers is not seal.proxy_headers
            or state.server.lifespan is not seal.lifespan
            or getattr(seal.lifespan, "config", None) is not seal.lifespan_config
            or seal.lifespan_config is not config
            or config.http_protocol_class is not seal.http_protocol_class
            or config.ws_protocol_class is not seal.ws_protocol_class):
        raise ManifestError("replay service dispatch changed")


def _verify_live_transport_ownership(state: _ServiceState, descriptor: _PreflightDescriptor,
                                     layout: ConditionLayout,
                                     profile_or_none: FrozenRecallProfile | None) -> None:
    receipt = state.transport_receipt
    if (_TRANSPORT_CAPS.get(receipt) is not descriptor or descriptor.claimed is not True
            or receipt not in _LIVE_TRANSPORTS or descriptor.layout is not layout
            or descriptor.profile is not profile_or_none or descriptor.clock.now != state.clock.now
            or descriptor.sink is not state.sink):
        raise ManifestError("replay service transport ownership changed")
    descriptor.sink._fd()
    if state.sink._capability not in _LIVE_SINKS:
        raise ManifestError("replay service transport ownership changed")


def _asgi_dispatch_chain(app: object) -> tuple[object, ...]:
    """Follow the finite middleware ``.app`` chain Uvicorn will dispatch."""
    chain: list[object] = []
    current = app
    for _ in range(16):
        chain.append(current)
        child = getattr(current, "app", None)
        if child is None:
            return tuple(chain)
        if child is current:
            break
        current = child
    raise ManifestError("replay service dispatch chain is invalid")


def _stop_replay_service(capability: str, handle: ReplayServiceHandle | None = None) -> None:
    """Stop only after join succeeds; a timed-out caller may safely retry."""
    receipt = _HANDLE_CAPS.get(capability)
    if receipt is None or (handle is not None and receipt.handle_ref() is not handle):
        raise ManifestError("replay service handle is not evaluator-issued")
    state = receipt.state
    lifecycle = receipt.lifecycle
    if type(state) is not _ServiceState or type(lifecycle) is not _ServiceLifecycle:
        raise ManifestError("replay service handle is not evaluator-issued")
    # Marking is atomic with attestation, but the bounded thread join is not
    # performed under that lock.  Once marked, future attestations fail even
    # if shutdown needs a retry after a timed-out join.
    with lifecycle.lock:
        current = _HANDLE_CAPS.get(capability)
        if (current is not receipt or (handle is not None and current.handle_ref() is not handle)
                or current.state is not state):
            raise ManifestError("replay service handle is not evaluator-issued")
        lifecycle.stopping = True
        state.server.should_exit = True
    # Concurrent/retried stops serialize destructive cleanup without making
    # attestation wait through an unbounded operation.
    with lifecycle.teardown_lock:
        current = _HANDLE_CAPS.get(capability)
        if current is None:
            return
        if current is not receipt or (handle is not None and current.handle_ref() is not handle) or current.state is not state:
            raise ManifestError("replay service handle is not evaluator-issued")
        state.thread.join(timeout=5)
        if state.thread.is_alive():
            raise ManifestError("replay service did not stop within bound")
        cleanup_error: BaseException | None = None
        try:
            state.sock.close()
        except BaseException as exc:
            cleanup_error = cleanup_error or exc
        descriptor = _TRANSPORT_CAPS.get(state.transport_receipt)
        if descriptor is None:
            cleanup_error = cleanup_error or ManifestError("transport receipt disappeared during shutdown")
        else:
            try:
                _release_preflight(state.transport_receipt, descriptor, close_sink=True)
            except BaseException as exc:
                cleanup_error = cleanup_error or exc
        _HANDLE_CAPS.pop(capability, None)
        if cleanup_error is not None:
            raise ManifestError("replay service cleanup failed") from cleanup_error
        if state.profile is not None and not verify_profile_hash(state.profile):
            raise ManifestError("sealed profile changed while service ran")
        if not verify_layout_hash(state.layout):
            raise ManifestError("sealed layout changed while service ran")


def _abandon_replay_service(capability: str) -> None:
    """Best-effort finalizer; never keep the handle alive or leak failures."""
    try:
        _stop_replay_service(capability)
    except BaseException:
        pass


def _catalog_hash(tools: list[object]) -> str:
    rendered = []
    for tool in tools:
        rendered.append({"name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema,
                         "outputSchema": tool.outputSchema})
    return _sha(_canonical(sorted(rendered, key=lambda item: item["name"]), "MCP tool catalog"))


def _function_seal(function: object) -> tuple[int, str | None]:
    """Pin both the callable object and its bytecode when available."""
    code = getattr(function, "__code__", None)
    payload = getattr(code, "co_code", None)
    return id(function), _sha(payload) if type(payload) is bytes else None


def _transport_seal(layout: ConditionLayout, profile: FrozenRecallProfile | None,
                    clock: VirtualClock, embedder: object | None, reranker: object | None,
                    reranker_receipt: object, registry: ReplayToolRegistry,
                    host: str, port: int, delay: int, app: FastMCP,
                    catalog: str) -> _TransportSeal:
    """Recompute the exact immutable authorization statement before bind."""
    listed = _run_async(app.list_tools())
    actual_catalog = _catalog_hash(listed)
    values = {
        "layout": (id(layout), layout.seal_sha256, layout.condition, layout.profile_hash),
        "profile": None if profile is None else (
            id(profile), profile.profile_sha256, profile.index_sha256,
            profile.membership_sha256, profile.corpus_lineage_sha256,
            profile.oracle_corpus_sha256, profile.embedding_fingerprint.digest if profile.embedding_fingerprint else None,
            profile.reranker_fingerprint.digest, profile.settings.service_delay_ms,
        ),
        "clock": _stamp(clock.now), "embedder": (id(embedder), getattr(getattr(embedder, "fingerprint", None), "digest", None)),
        "reranker": (id(reranker), getattr(getattr(reranker, "fingerprint", None), "digest", None), reranker_receipt),
        "registry": (id(registry), registry.digest.sha256), "host": host, "port": port,
        "path": "/mcp", "delay_ms": delay, "catalog": (catalog, actual_catalog),
        "mcp": _package_version("mcp"), "uvicorn": _package_version("uvicorn"),
        "serve": _function_seal(uvicorn.Server.serve),
    }
    encoded = _canonical(values, "transport seal")
    return _TransportSeal(_sha(encoded), encoded)


def _sleep_additive(delay_ms: int) -> int:
    """Enforce the configured delay *after* work, never as a deadline.

    A slow retrieval therefore costs ``compute + delay`` rather than consuming
    its delay allowance while it computes.
    """
    start = time.monotonic_ns()
    if delay_ms:
        time.sleep(delay_ms / 1_000)
    return time.monotonic_ns() - start


def _run_async(coro: object) -> object:
    """Run the tiny controller-side readiness coroutine from sync or async tests."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)  # type: ignore[arg-type]
    result: list[object] = []; failure: list[BaseException] = []
    def runner() -> None:
        try: result.append(asyncio.run(coro))  # type: ignore[arg-type]
        except BaseException as exc: failure.append(exc)
    thread = threading.Thread(target=runner, daemon=True); thread.start(); thread.join(timeout=10)
    if thread.is_alive(): raise ManifestError("bounded MCP controller coroutine timed out")
    if failure: raise failure[0]
    return result[0] if result else None


def _create_app(core: LiteralReplay, tools: object | None, sink: ReplayTraceSink, delay_ms: int,
                trace_identity: dict[str, object]) -> tuple[FastMCP, str]:
    app = FastMCP("session-recall-replay", streamable_http_path="/mcp", host="127.0.0.1", port=0,
                  log_level="ERROR", stateless_http=True)
    invalid = False
    def guarded(name: str, fn: Callable[..., object], *args: object, **kwargs: object) -> object:
        nonlocal invalid
        start = time.monotonic_ns(); native: dict[str, object] = {}; ok = False
        try:
            if invalid:
                raise ManifestError("replay service is invalid")
            result = fn(*args, **kwargs); _validate_public(result); ok = True
            if tools is not None and hasattr(tools, "evaluator_provenance"):
                native = tools.evaluator_provenance(result)
            public = {"result": result}
            return CallToolResult(content=[TextContent(type="text", text=_canonical(public, "MCP result").decode("utf-8"))],
                                  structuredContent=public, isError=False)
        except Exception as exc:
            invalid = True
            native = {"error_class": type(exc).__name__}; public = {"error": "invalid replay call"}
            return CallToolResult(content=[TextContent(type="text", text=_canonical(public, "MCP error").decode("utf-8"))],
                                  structuredContent=public, isError=True)
        finally:
            end_compute = time.monotonic_ns(); enforced = _sleep_additive(delay_ms); end = time.monotonic_ns()
            try:
                trace_public = locals().get("public", {"error": "invalid replay call"})
                public_bytes = len(_canonical(trace_public, "trace public result"))
                items = len(result) if type(locals().get("result")) is list else 1
            except Exception:
                public_bytes, items = 0, 0
            try:
                sink.append({"start_ns": start, "end_ns": end, "compute_ns": end_compute-start,
                             "delay_ns": enforced, "enforced_delay_ns": enforced,
                             "tool": name, "ok": ok, "valid": ok, "error_class": native.get("error_class"),
                             "public_bytes": public_bytes, "items": items, "public": trace_public,
                             "native": native, **trace_identity})
            except Exception:
                invalid = True
                raise ManifestError("replay trace append invalidated service")
    def exact(arguments: dict[str, object], allowed: set[str], required: set[str]) -> dict[str, object]:
        if type(arguments) is not dict or set(arguments) - allowed or required - set(arguments):
            raise ManifestError("invalid replay tool arguments")
        return arguments
    def configure(name: str, schema: dict[str, object], output: dict[str, object] | None = None) -> None:
        registered = app._tool_manager._tools[name]
        registered.fn_metadata.arg_model = _PermissiveMcpArguments
        # ``Tool.output_schema`` is a cached display property.  Keep FastMCP's
        # unstructured result conversion (so it cannot emit validation details),
        # while publishing the exact public output envelope in list-tools.
        # Publish a real closed contract.  FastMCP's inference from **kwargs
        # is intentionally not used because it would advertise any-object.
        success = {"type": "object", "additionalProperties": False,
                   "properties": {"result": output or {"type": "object"}}, "required": ["result"]}
        failure = {"type": "object", "additionalProperties": False,
                   "properties": {"error": {"type": "string"}}, "required": ["error"]}
        registered.__dict__["output_schema"] = {"oneOf": [success, failure]}
        registered.parameters = schema
    scalar_string = {"type": "string"}
    nullable_string = {"type": ["string", "null"]}
    nullable_integer = {"type": ["integer", "null"]}
    list_item = {"type": "object", "additionalProperties": False, "properties": {
        "evidence_id": scalar_string, "path": scalar_string, "size": {"type": "integer"}, "sha256": scalar_string},
        "required": ["evidence_id", "path", "size", "sha256"]}
    search_item = {"type": "object", "additionalProperties": False, "properties": {
        "evidence_id": scalar_string, "path": scalar_string, "byte_offset": {"type": "integer"},
        "line": {"type": "integer"}, "preview": scalar_string},
        "required": ["evidence_id", "path", "byte_offset", "line", "preview"]}
    envelope = lambda item: {"type": "object", "additionalProperties": False, "properties": {
        "schema_version": {"type": "integer"}, "items": {"type": "array", "items": item},
        "truncated": {"type": "boolean"}, "next": nullable_string},
        "required": ["schema_version", "items", "truncated", "next"]}
    read_output = {"type": "object", "additionalProperties": False, "properties": {
        "schema_version": {"type": "integer"}, "evidence_id": scalar_string, "path": scalar_string,
        "text": scalar_string, "start_byte": {"type": "integer"}, "end_byte": {"type": "integer"},
        "eof": {"type": "boolean"}, "next_byte": nullable_integer},
        "required": ["schema_version", "evidence_id", "path", "text", "start_byte", "end_byte", "eof", "next_byte"]}
    time_output = {"type": "object", "additionalProperties": False, "properties": {
        "schema_version": {"type": "integer"}, "timestamp": scalar_string, "epoch": {"type": "integer"}},
        "required": ["schema_version", "timestamp", "epoch"]}
    # The registered fixture schemas are already closed declarative contracts.
    outputs = [_thaw_json(spec.output_schema) for spec in core._state().specs.values()]
    inputs = [_thaw_json(spec.input_schema) for spec in core._state().specs.values()]
    invocation_output = {"type": "object", "additionalProperties": False, "properties": {
        "schema_version": {"type": "integer"}, "tool": scalar_string,
        "output": {"oneOf": outputs}}, "required": ["schema_version", "tool", "output"]}
    @app.tool(name="list_files", description="List sealed replay files.")
    def list_files(**arguments: Any) -> dict[str, object]: return guarded("list_files", lambda: core.list_files(**exact(arguments, {"area", "prefix", "after", "limit"}, {"area"})).canonical())
    @app.tool(name="read_file", description="Read a sealed replay file.")
    def read_file(**arguments: Any) -> dict[str, object]: return guarded("read_file", lambda: core.read_file(**exact(arguments, {"area", "path", "start_byte", "max_bytes"}, {"area", "path"})).canonical())
    @app.tool(name="literal_search", description="Literal search over an allowed replay area.")
    def literal_search(**arguments: Any) -> dict[str, object]: return guarded("literal_search", lambda: core.search_text(**exact(arguments, {"area", "query", "path_prefix", "after", "limit"}, {"area", "query"})).canonical())
    @app.tool(name="current_time", description="Read the sealed replay time.")
    def current_time(**arguments: Any) -> dict[str, object]: return guarded("current_time", lambda: (exact(arguments, set(), set()), core.current_time().canonical())[1])
    @app.tool(name="replay_invoke", description="Run one sealed declarative replay fixture.")
    def replay_invoke(**arguments: Any) -> dict[str, object]: return guarded("replay_invoke", lambda: core.invoke(**exact(arguments, {"name", "input"}, {"name", "input"})).canonical())
    if tools is not None:
        @app.tool(name="search", description="Search sealed pre-prompt session evidence.")
        def search(**arguments: Any) -> object: return guarded("search", lambda: tools.search(**exact(arguments, {"query", "limit"}, {"query"})))
        @app.tool(name="expand", description="Expand an opaque evidence cursor.")
        def expand(**arguments: Any) -> object: return guarded("expand", lambda: tools.expand(**exact(arguments, {"cursor", "before", "after"}, {"cursor"})))
        @app.tool(name="step", description="Step from an opaque evidence cursor.")
        def step(**arguments: Any) -> object: return guarded("step", lambda: tools.step(**exact(arguments, {"cursor", "direction", "count"}, {"cursor", "direction"})))
        @app.tool(name="grep", description="Literal grep over sealed session evidence.")
        def grep(**arguments: Any) -> object: return guarded("grep", lambda: tools.grep(**exact(arguments, {"query", "limit"}, {"query"})))
        @app.tool(name="recent_sessions", description="List opaque recent session references.")
        def recent_sessions(**arguments: Any) -> object: return guarded("recent_sessions", lambda: tools.recent_sessions(**exact(arguments, {"limit"}, set())))
    # Override FastMCP's broad ``**kwargs`` schema only after replacing its
    # argument model.  The SDK therefore advertises exact contracts but never
    # gets to format raw invalid input before ``guarded`` sees it.
    configure("list_files", {"type":"object","properties":{"area":{"type":"string"},"prefix":{"type":"string"},"after":{"type":["string","null"]},"limit":{"type":"integer"}},"required":["area"],"additionalProperties":False}, envelope(list_item))
    configure("read_file", {"type":"object","properties":{"area":{"type":"string"},"path":{"type":"string"},"start_byte":{"type":"integer"},"max_bytes":{"type":"integer"}},"required":["area","path"],"additionalProperties":False}, read_output)
    configure("literal_search", {"type":"object","properties":{"area":{"type":"string"},"query":{"type":"string"},"path_prefix":{"type":"string"},"after":{"type":["string","null"]},"limit":{"type":"integer"}},"required":["area","query"],"additionalProperties":False}, envelope(search_item))
    configure("current_time", {"type":"object","properties":{},"additionalProperties":False}, time_output)
    configure("replay_invoke", {"type":"object","properties":{"name":{"type":"string"},"input":{"oneOf": inputs}},"required":["name","input"],"additionalProperties":False}, invocation_output)
    if tools is not None:
        evidence = {"type": "object", "additionalProperties": False,
                    "properties": {"evidence_id": {"type": "string"}, "cursor": {"type": "string"},
                                   "source": {"enum": ["claude", "codex"]}, "role": {"enum": ["user", "assistant", "tool"]},
                                   "snippet": {"type": "string"}, "occurred_at": {"type": "string"},
                                   "when_human": {"type": "string"}, "score": {"type": "number"}},
                    "required": ["evidence_id", "cursor", "source", "role", "snippet", "occurred_at", "when_human", "score"]}
        sessions = {"type": "object", "additionalProperties": False,
                    "properties": {"session_ref": {"type": "string"}, "source": {"enum": ["claude", "codex"]},
                                   "turns": {"type": "integer", "minimum": 1}, "occurred_at": {"type": "string"},
                                   "when_human": {"type": "string"}, "label": {"type": "string"}},
                    "required": ["session_ref", "source", "turns", "occurred_at", "when_human", "label"]}
        for name, schema in {
            "search":{"type":"object","properties":{"query":{"type":"string"},"limit":{"type":"integer"}},"required":["query"],"additionalProperties":False},
            "expand":{"type":"object","properties":{"cursor":{"type":"string"},"before":{"type":"integer"},"after":{"type":"integer"}},"required":["cursor"],"additionalProperties":False},
            "step":{"type":"object","properties":{"cursor":{"type":"string"},"direction":{"enum":["next","prev"]},"count":{"type":"integer"}},"required":["cursor","direction"],"additionalProperties":False},
            "grep":{"type":"object","properties":{"query":{"type":"string"},"limit":{"type":"integer"}},"required":["query"],"additionalProperties":False},
            "recent_sessions":{"type":"object","properties":{"limit":{"type":"integer"}},"additionalProperties":False},
        }.items(): configure(name, schema, {"type": "array", "items": sessions if name == "recent_sessions" else evidence})
    catalog = _run_async(app.list_tools())
    return app, _catalog_hash(catalog)


async def _ready(url: str, expected_hash: str) -> None:
    async with streamablehttp_client(url, timeout=5) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            if _catalog_hash(list(listed.tools)) != expected_hash:
                raise ManifestError("MCP readiness catalog mismatch")


def _validate_start_arguments(layout: ConditionLayout, profile: FrozenRecallProfile | None,
                              clock: VirtualClock, embedder: object | None,
                              reranker: object | None, registry: ReplayToolRegistry,
                              sink: ReplayTraceSink, host: str, port: int) -> int:
    if type(host) is not str or host != "127.0.0.1" or type(port) is not int or port < 0 or port > 65535:
        raise ManifestError("replay service accepts only numeric IPv4 loopback and an exact port")
    if (type(layout) is not ConditionLayout or type(clock) is not VirtualClock or clock.now != layout.t0
            or type(registry) is not ReplayToolRegistry or type(sink) is not ReplayTraceSink):
        raise ManifestError("invalid replay service configuration")
    registry._validate_locked()
    if layout.condition in {"R0", "R1"}:
        if profile is not None or embedder is not None or reranker is not None:
            raise ManifestError("R0/R1 accept no Recall backend")
        return 0
    if layout.condition == "R2":
        if type(profile) is not FrozenRecallProfile or profile.layout is not layout:
            raise ManifestError("R2 profile does not match layout")
        if type(getattr(embedder, "fingerprint", None)) is not EmbeddingFingerprint:
            raise ManifestError("R2 query embedder is malformed")
        _require_preflight(embedder, profile.settings)
        if profile.reranker_fingerprint.backend_kind == "none":
            if reranker is not None: raise ManifestError("R2 none reranker must not receive a backend")
        return profile.settings.service_delay_ms
    if layout.condition == "oracle":
        if type(profile) is not FrozenRecallProfile or profile.layout is not layout or embedder is not None or reranker is not None:
            raise ManifestError("oracle backend combination is invalid")
        return profile.settings.service_delay_ms
    raise ManifestError("unknown replay condition")


def _release_preflight(receipt: _TransportReceipt, descriptor: _PreflightDescriptor,
                       *, close_sink: bool) -> None:
    _TRANSPORT_CAPS.pop(receipt, None)
    _LIVE_TRANSPORTS.discard(receipt)
    _PREFLIGHT_SINKS.discard(descriptor.sink._capability)
    _LIVE_SINKS.discard(descriptor.sink._capability)
    try:
        if descriptor.store is not None:
            descriptor.store.close()
    finally:
        try: descriptor.core.close()
        finally:
            if close_sink:
                descriptor.sink.close()


def cancel_preflight_replay_transport(receipt: object) -> None:
    """Explicitly abandon an unused preflight and release evaluator resources."""
    descriptor = _TRANSPORT_CAPS.get(receipt) if type(receipt) is _TransportReceipt else None
    if descriptor is None or descriptor.claimed:
        raise ManifestError("transport receipt is not an unused evaluator receipt")
    _release_preflight(receipt, descriptor, close_sink=True)


def _abandon_preflight(receipt_ref: weakref.ReferenceType[_TransportReceipt], descriptor: _PreflightDescriptor) -> None:
    """Receipt GC must not retain an unstarted store/core/sink indefinitely."""
    receipt = receipt_ref()
    if receipt is not None:
        _release_preflight(receipt, descriptor, close_sink=True)
    elif not descriptor.claimed:
        _PREFLIGHT_SINKS.discard(descriptor.sink._capability)
        try:
            if descriptor.store is not None:
                descriptor.store.close()
        finally:
            try:
                descriptor.core.close()
            finally:
                descriptor.sink.close()


def preflight_replay_transport(layout: ConditionLayout, profile_or_none: FrozenRecallProfile | None,
                               clock: VirtualClock, query_embedder_or_none: object | None,
                               query_reranker_or_none: object | None, replay_registry: ReplayToolRegistry,
                               trace_sink: ReplayTraceSink, *, host: str = "127.0.0.1", port: int = 0,
                               query_reranker_receipt: object = None) -> object:
    """Issue a single-use exact receipt after all fallible service setup.

    It deliberately does not bind or connect a socket.  The descriptor owns
    the immutable core/store/tools/app that ``start`` will serve verbatim.
    """
    # This is a public capability boundary: validate the complete frozen
    # objects before dereferencing *any* nested profile member.  A frozen
    # dataclass can still be corrupted through object.__setattr__, so its type
    # alone is not an authorization to inspect its fingerprints or settings.
    try:
        if type(layout) is not ConditionLayout or not verify_layout_hash(layout):
            raise ManifestError("replay layout is not sealed and verified")
        if profile_or_none is not None:
            if type(profile_or_none) is not FrozenRecallProfile or not verify_profile_hash(profile_or_none):
                raise ManifestError("replay profile is not sealed and verified")
        delay = _validate_start_arguments(layout, profile_or_none, clock, query_embedder_or_none,
                                          query_reranker_or_none, replay_registry, trace_sink, host, port)
        # Reranker receipt is part of the exact preflight, rather than an
        # omitted optional assertion in the start path.  It is deliberately
        # after the complete profile verification above.
        if (type(profile_or_none) is FrozenRecallProfile and profile_or_none.condition == "R2"
                and profile_or_none.reranker_fingerprint.backend_kind != "none"):
            _require_reranker_receipt(query_reranker_or_none, profile_or_none.reranker_fingerprint,
                                      query_reranker_receipt)
        sink_capability = trace_sink._capability
        if sink_capability in _PREFLIGHT_SINKS or sink_capability in _LIVE_SINKS:
            raise ManifestError("trace sink already owns a preflight or live replay service")
        trace_sink._fd()
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError("invalid replay transport preflight") from exc
    core: LiteralReplay | None = None
    store: ExperimentQueryStore | None = None
    try:
        core = build_replay_core(layout, clock, replay_registry)
        tools: object | None = None
        if layout.condition == "R2":
            store = open_query_only_profile(profile_or_none, query_embedder_or_none, cross_thread_read_only=True)  # type: ignore[arg-type]
            tools = NormalizedRecallTools(profile_or_none, store, clock, query_embedder_or_none,
                                          query_reranker_or_none, query_reranker_receipt)  # type: ignore[arg-type]
        elif layout.condition == "oracle":
            store = open_query_only_profile(profile_or_none, None, cross_thread_read_only=True)  # type: ignore[arg-type]
            tools = OracleExactTools(profile_or_none, store, clock)  # type: ignore[arg-type]
        identity = {
            "layout_sha256": layout.seal_sha256,
            "profile_sha256": profile_or_none.profile_sha256 if profile_or_none else None,
            "index_sha256": profile_or_none.index_sha256 if profile_or_none else None,
            "membership_sha256": profile_or_none.membership_sha256 if profile_or_none else None,
            "corpus_lineage_sha256": profile_or_none.corpus_lineage_sha256 if profile_or_none else None,
            "oracle_corpus_sha256": profile_or_none.oracle_corpus_sha256 if profile_or_none else None,
            "registry_digest": replay_registry.digest.sha256,
            "t0": _stamp(clock.now), "delay_ms": delay,
            "embedding_fingerprint": (profile_or_none.embedding_fingerprint.digest if profile_or_none and profile_or_none.embedding_fingerprint else None),
            "reranker_fingerprint": (profile_or_none.reranker_fingerprint.digest if profile_or_none else None),
            "host": host, "path": "/mcp", "mcp": _package_version("mcp"), "uvicorn": _package_version("uvicorn"),
        }
        trace_identity = {**identity, "transport_schema_sha256": "pending"}
        app, catalog = _create_app(core, tools, trace_sink, delay, trace_identity)
        identity["transport_schema_sha256"] = catalog
        trace_identity["transport_schema_sha256"] = catalog
        # The ASGI object is built before bind too, so the service thread has
        # no hidden bootstrap work besides the controlled Uvicorn loop.
        asgi = app.streamable_http_app()
        receipt = _TransportReceipt(secrets.token_urlsafe(32))
        seal = _transport_seal(layout, profile_or_none, clock, query_embedder_or_none,
            query_reranker_or_none, query_reranker_receipt, replay_registry, host, port, delay, app, catalog)
        descriptor = _PreflightDescriptor(layout, profile_or_none, clock, query_embedder_or_none,
            query_reranker_or_none, query_reranker_receipt, replay_registry, trace_sink, host, port,
            delay, core, store, tools, app, asgi, catalog, seal)
        _TRANSPORT_CAPS[receipt] = descriptor
        _PREFLIGHT_SINKS.add(trace_sink._capability)
        weakref.finalize(receipt, _abandon_preflight, weakref.ref(receipt), descriptor)
        return receipt
    except BaseException as exc:
        if store is not None:
            try: store.close()
            except BaseException: pass
        if core is not None:
            try: core.close()
            except BaseException: pass
        if isinstance(exc, ManifestError): raise
        raise ManifestError("replay transport preflight failed") from exc


def start_replay_service(layout: ConditionLayout, profile_or_none: FrozenRecallProfile | None,
                         clock: VirtualClock, query_embedder_or_none: object | None,
                         query_reranker_or_none: object | None, replay_registry: ReplayToolRegistry,
                         trace_sink: ReplayTraceSink, *, host: str = "127.0.0.1", port: int = 0,
                         query_reranker_receipt: object = None, transport_receipt: object = None) -> ReplayServiceHandle:
    descriptor = _require_transport_receipt(transport_receipt)
    try:
        # Compare every mutable caller input with the preflight descriptor.  Do
        # not upgrade or rewrite a receipt here.
        if (descriptor.layout is not layout or descriptor.profile is not profile_or_none or type(clock) is not VirtualClock or descriptor.clock.now != clock.now
                or descriptor.embedder is not query_embedder_or_none or descriptor.reranker is not query_reranker_or_none
                or descriptor.reranker_receipt != query_reranker_receipt or descriptor.registry is not replay_registry
                or descriptor.sink is not trace_sink or descriptor.host != host or descriptor.port != port):
            raise ManifestError("transport receipt is not evaluator-issued or changed")
        delay = _validate_start_arguments(layout, profile_or_none, clock, query_embedder_or_none,
                                          query_reranker_or_none, replay_registry, trace_sink, host, port)
        if delay != descriptor.delay_ms or not verify_layout_hash(layout) or (profile_or_none is not None and not verify_profile_hash(profile_or_none)):
            raise ManifestError("transport receipt is not evaluator-issued or changed")
        current_seal = _transport_seal(layout, profile_or_none, clock, query_embedder_or_none,
            query_reranker_or_none, query_reranker_receipt, replay_registry, host, port, delay,
            descriptor.app, descriptor.catalog_sha256)
        if current_seal != descriptor.seal:
            raise ManifestError("transport receipt is not evaluator-issued or changed")
        trace_sink._fd()
        if transport_receipt in _LIVE_TRANSPORTS or trace_sink._capability in _LIVE_SINKS:
            raise ManifestError("replay transport receipt or trace sink is already owned by a live service")
    except BaseException:
        _release_preflight(transport_receipt, descriptor, close_sink=True)
        raise
    sock: socket.socket | None = None
    server: uvicorn.Server | None = None
    thread: threading.Thread | None = None
    descriptor.claimed = True; _LIVE_TRANSPORTS.add(transport_receipt); _LIVE_SINKS.add(trace_sink._capability)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port)); sock.listen(128)
        actual_port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(descriptor.asgi, host=host, port=actual_port, log_level="critical", access_log=False))
        entered = threading.Event(); boot_error: list[BaseException] = []
        def serve() -> None:
            try:
                if descriptor.store is not None: descriptor.store.handoff_to_current_thread()
                entered.set()
                asyncio.run(server.serve(sockets=[sock]))
            except BaseException as exc:
                boot_error.append(exc); entered.set()
            finally:
                if descriptor.store is not None:
                    try: descriptor.store.release_replay_owner()
                    except BaseException as exc: boot_error.append(exc)
        # The controller must remain bounded even if an injected server loop
        # ignores Uvicorn's cooperative shutdown flag.
        thread = threading.Thread(target=serve, daemon=True); thread.start()
        if not entered.wait(5):
            raise ManifestError("replay service startup timed out")
        if boot_error: raise ManifestError("replay service startup failed") from boot_error[0]
        url = f"http://127.0.0.1:{actual_port}/mcp"; _run_async(_ready(url, descriptor.catalog_sha256))
        versions = {"mcp": _package_version("mcp"), "uvicorn": _package_version("uvicorn"), "fastmcp": "mcp.server.fastmcp@" + _package_version("mcp")}
        state = _ServiceState(layout, profile_or_none, clock, replay_registry.digest.sha256, descriptor.catalog_sha256,
            url, actual_port, server, sock, thread, descriptor.core, descriptor.store, trace_sink, True, versions,
            transport_receipt)
        return ReplayServiceHandle(state, _ServiceLifecycle(), _seal_live_uvicorn_dispatch(server, descriptor.asgi))
    except BaseException as exc:
        if server is not None:
            server.should_exit = True
            server.force_exit = True
        if sock is not None:
            try: sock.close()
            except OSError: pass
        if thread is not None:
            thread.join(timeout=1)
        _release_preflight(transport_receipt, descriptor, close_sink=True)
        if isinstance(exc, ManifestError): raise
        raise ManifestError("replay service startup failed") from exc


def write_mcp_config(service: ReplayServiceHandle, destination: Path) -> None:
    state = service._state()
    if not isinstance(destination, Path) or not destination.is_absolute() or destination.exists(): raise ManifestError("MCP config destination must be fresh")
    for root in (state.layout.root, state.layout.agent_root, state.layout.builder_root, state.layout.service_root):
        if destination.parent.resolve(strict=False).is_relative_to(root.resolve(strict=False)): raise ManifestError("MCP config destination is inside a replay root")
    parent = destination.parent
    if not parent.is_dir() or parent.is_symlink(): raise ManifestError("MCP config parent is unsafe")
    # Capture path identity *before* opening it.  A replacement at the first
    # os.open otherwise gives us a valid descriptor for an attacker-selected
    # directory and makes the later fstat/stat comparison meaningless.
    try:
        preopen_parent = os.lstat(parent)
    except OSError as exc:
        raise ManifestError("MCP config parent is unsafe") from exc
    if not stat.S_ISDIR(preopen_parent.st_mode) or stat.S_ISLNK(preopen_parent.st_mode):
        raise ManifestError("MCP config parent is unsafe")
    expected_parent = (preopen_parent.st_dev, preopen_parent.st_ino)
    data = f'[mcp_servers.replay]\nurl = "{state.url}"\n'.encode("utf-8")
    created = False
    fd_parent: int | None = None
    fd: int | None = None
    try:
        fd_parent = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        parent_identity = os.fstat(fd_parent)
        if (parent_identity.st_dev, parent_identity.st_ino) != expected_parent:
            raise ManifestError("MCP config parent changed")
        fd = os.open(destination.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd_parent)
        created = True
        os.fchmod(fd, 0o600)
        offset = 0
        while offset < len(data):
            written = os.write(fd, data[offset:])
            if type(written) is not int or written <= 0:
                raise OSError("partial config write")
            offset += written
        os.fsync(fd)
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            raise ManifestError("MCP config mode is unsafe")
        # The fd still names the original directory after a rename.  Re-open
        # the pathname's identity too, otherwise a replacement can make us
        # report success for a file now unreachable at ``destination``.
        current_lstat = os.lstat(parent)
        current_stat = os.stat(parent)
        if (parent_identity.st_dev, parent_identity.st_ino) != expected_parent or (
                current_lstat.st_dev, current_lstat.st_ino) != expected_parent or (
                current_stat.st_dev, current_stat.st_ino) != expected_parent:
            raise ManifestError("MCP config parent changed")
        os.fsync(fd_parent)
    except (OSError, ManifestError) as exc:
        if fd is not None:
            try: os.close(fd)
            except OSError: pass
            fd = None
        if created and fd_parent is not None:
            try:
                os.unlink(destination.name, dir_fd=fd_parent)
                os.fsync(fd_parent)
            except OSError:
                pass
        if isinstance(exc, ManifestError):
            raise
        raise ManifestError("unable to write safe MCP config") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if fd_parent is not None:
            os.close(fd_parent)
