"""Deterministic, condition-neutral primitives for causal replay.

This module intentionally exposes a tiny *literal* file interface.  It is not
an emulation of a shell, ``rg``, or ``jq``.  External replays are declarative
fixtures rather than caller-provided code: that makes the purity boundary
mechanically checkable instead of a promise attached to an arbitrary handler.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import base64
import codecs
import hmac
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import unicodedata
import weakref
from typing import Any

from .bundle import (
    ConditionLayout,
    _LOCK_CAPABILITIES,
    _MATERIALIZATION_CAPABILITIES,
    _layout_capability_snapshot,
)
from .models import ManifestError, VirtualClock, canonical_json_bytes


_AREAS = frozenset({"task", "repository", "history"})
_HASH = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_MAX_PATH = 1024
_MAX_QUERY = 4096
_MAX_LIST_LIMIT = 100
_MAX_SEARCH_LIMIT = 50
_MAX_READ_BYTES = 32768
_MAX_OUTPUT_BYTES = 131072
_MAX_FIXTURE_BYTES = 1_048_576
_MAX_FIXTURE_RESPONSES = 1000
_PREVIEW_BYTES = 240
_SCAN_BLOCK = 65536
_SPEC_CAPABILITIES: dict[str, tuple["ReplayToolSpec", tuple[object, ...], tuple[tuple[bytes, object], ...], datetime]] = {}
_REGISTRY_CAPABILITIES: dict[str, tuple["ReplayToolRegistry", tuple["ReplayToolSpec", ...], "ReplayRegistryDigest"]] = {}
_CORE_CAPABILITIES: dict[str, tuple[weakref.ReferenceType["LiteralReplay"], "_CoreState"]] = {}
_PRIVATE_KEY = re.compile(r"(?:private|session|native|uuid|path|root|secret|token|credential|password|apikey)", re.I)
_COMPACT_NATIVE = re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
_PATH_TEXT = re.compile(r"(?:^|[\s\"'=(])(?:/[^\s\"']+|[A-Za-z]:\\[^\s\"']+|\\\\[^\s\"']+)")
_SECRET_TEXT = re.compile(r"(?i)(?:\b(?:secret|password|credential|api[ _-]?key)\b|\bbearer\s+\S+|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|\bAKIA[0-9A-Z]{16}\b)")
_OPENAI_SECRET = re.compile(r"(?i)(?<![A-Za-z0-9_-])sk-(?:[A-Za-z0-9]+-)+[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])")
_RFC3339_TEXT = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp(value: datetime) -> str:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise ManifestError("clock must be aware UTC")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _strict_json(data: bytes, label: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{label} has a UTF-8 BOM")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates,
                          parse_float=_no_float, parse_constant=_no_float)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError(f"invalid {label} JSON") from exc


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _no_float(value: str) -> None:
    raise ValueError("floating values are forbidden")


def _canonical_value(value: object, label: str) -> Any:
    try:
        _exact_json_types(value, label)
        data = canonical_json_bytes(value)
        return _strict_json(data, label)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(f"invalid {label} JSON value") from exc


def _canonical_bytes(value: object, label: str) -> bytes:
    """Canonicalize an already validated public value without leaking type errors."""
    try:
        _exact_json_types(value, label)
        return canonical_json_bytes(value)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError(f"invalid {label} JSON value") from exc


def _integer(value: object, label: str, maximum: int) -> int:
    if type(value) is not int or value < 1 or value > maximum:
        raise ManifestError(f"invalid {label}")
    return value


def _safe_relative(value: object, label: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str or (not value and not allow_empty):
        raise ManifestError(f"invalid {label} path")
    if len(value) > _MAX_PATH or value.startswith("/") or "\\" in value or "\0" in value:
        raise ManifestError(f"invalid {label} path")
    if unicodedata.normalize("NFC", value) != value:
        raise ManifestError(f"invalid {label} path")
    if not value and allow_empty:
        return value
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ManifestError(f"invalid {label} path")
    return value


def _safe_text(value: object, label: str, maximum: int) -> str:
    if type(value) is not str or not value or len(value.encode("utf-8")) > maximum:
        raise ManifestError(f"invalid {label}")
    if "\0" in value or unicodedata.normalize("NFC", value) != value:
        raise ManifestError(f"invalid {label}")
    return value


def _exact_json_types(value: object, label: str) -> None:
    """Reject subclasses before JSON canonicalization can erase their type."""
    if value is None or type(value) in {str, int, bool}:
        return
    if type(value) is list:
        for item in value:
            _exact_json_types(item, label)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ManifestError(f"invalid {label} JSON value")
            _exact_json_types(item, label)
        return
    raise ManifestError(f"invalid {label} JSON value")


def _open_root(path: Path) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ManifestError("sealed replay root is unsafe") from exc


def _open_regular(root: Path, relpath: str) -> int:
    relpath = _safe_relative(relpath, "file")
    current = _open_root(root)
    try:
        for part in relpath.split("/")[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = child
        final = os.open(relpath.split("/")[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=current)
        if not stat.S_ISREG(os.fstat(final).st_mode):
            os.close(final)
            raise ManifestError("replay path is not a regular file")
        return final
    except OSError as exc:
        raise ManifestError("unsafe replay file path") from exc
    finally:
        os.close(current)


def _read_fd(fd: int, *, limit: int | None = None) -> bytes:
    blocks: list[bytes] = []
    total = 0
    while True:
        want = _SCAN_BLOCK if limit is None else min(_SCAN_BLOCK, limit - total)
        if want <= 0:
            break
        block = os.read(fd, want)
        if not block:
            break
        blocks.append(block)
        total += len(block)
    return b"".join(blocks)


def _stream_hash_and_utf8(fd: int) -> tuple[str, int]:
    """Hash and validate a regular file without retaining its contents."""
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    total = 0
    try:
        while block := os.read(fd, _SCAN_BLOCK):
            digest.update(block)
            decoder.decode(block, final=False)
            total += len(block)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise ManifestError("replay file is not strict UTF-8") from exc
    return digest.hexdigest(), total


def _freeze_json(value: object) -> object:
    if type(value) is dict:
        return ("object", tuple((key, _freeze_json(item)) for key, item in value.items()))
    if type(value) is list:
        return ("array", tuple(_freeze_json(item) for item in value))
    return value


def _thaw_json(value: object) -> object:
    if type(value) is tuple and len(value) == 2 and value[0] == "object":
        return {key: _thaw_json(item) for key, item in value[1]}
    if type(value) is tuple and len(value) == 2 and value[0] == "array":
        return [_thaw_json(item) for item in value[1]]
    return value


@dataclass(frozen=True)
class ReplayEnvelope:
    schema_version: int
    items: tuple[dict[str, object], ...]
    truncated: bool
    next: str | None

    def canonical(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "items": [dict(item) for item in self.items],
                "truncated": self.truncated, "next": self.next}


@dataclass(frozen=True)
class ReplayRead:
    schema_version: int
    evidence_id: str
    path: str
    text: str
    start_byte: int
    end_byte: int
    eof: bool
    next_byte: int | None

    def canonical(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "evidence_id": self.evidence_id,
                "path": self.path, "text": self.text, "start_byte": self.start_byte,
                "end_byte": self.end_byte, "eof": self.eof, "next_byte": self.next_byte}


@dataclass(frozen=True)
class ReplayTime:
    schema_version: int
    timestamp: str
    epoch: int

    def canonical(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "timestamp": self.timestamp, "epoch": self.epoch}


@dataclass(frozen=True)
class ReplayInvocation:
    schema_version: int
    tool: str
    output: object

    def canonical(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "tool": self.tool, "output": self.output}


@dataclass(frozen=True)
class _FileEntry:
    area: str
    evidence_id: str
    path: str
    disk_relpath: str
    size: int
    sha256: str
    device: int
    inode: int
    mtime_ns: int


@dataclass(frozen=True)
class _BoundLayout:
    """Primitive construction snapshot; never retains caller dataclasses."""

    root: Path
    agent_root: Path
    layout_control_sha256: str
    root_device: int
    root_inode: int
    agent_device: int
    agent_inode: int
    condition: str
    case_id: str
    t0: datetime
    private_markers: tuple[str, ...]


@dataclass(frozen=True)
class _RuntimeSpec:
    name: str
    input_schema: object
    output_schema: object
    pairs: tuple[tuple[bytes, object], ...]
    input_limit: int
    output_limit: int


@dataclass(frozen=True)
class _CoreState:
    bound: _BoundLayout
    entries: tuple[_FileEntry, ...]
    by_area: dict[str, tuple[_FileEntry, ...]]
    snapshots: dict[tuple[str, str], object]
    specs: dict[str, _RuntimeSpec]
    registry_digest: ReplayRegistryDigest
    snapshot_sha256: str
    cursor_key: bytes


@dataclass(frozen=True)
class ReplayToolSpec:
    """An evaluator-issued declarative replay fixture.

    ``fixture_bytes`` must be canonical JSON with exact input/output pairs;
    the registry never accepts a Python callback or a capability label supplied
    by an experiment caller.
    """

    name: str
    input_schema: object
    output_schema: object
    fixture_bytes: bytes
    input_limit: int
    output_limit: int
    capability: str = ""

    @property
    def fixture_sha256(self) -> str:
        return _sha(self.fixture_bytes)


@dataclass(frozen=True)
class ReplayRegistryDigest:
    schema_version: int
    sha256: str

    def canonical(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "sha256": self.sha256}


def _spec_snapshot(spec: ReplayToolSpec) -> tuple[object, ...]:
    try:
        return (spec.name, _canonical_bytes(spec.input_schema, "input schema"),
                _canonical_bytes(spec.output_schema, "output schema"),
                spec.fixture_bytes, spec.fixture_sha256, spec.input_limit, spec.output_limit)
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError("invalid replay tool spec") from exc


def _validate_tool_name(value: object) -> str:
    if type(value) is not str or not re.fullmatch(r"[a-z][a-z0-9]*(?:[._][a-z0-9]+)*", value):
        raise ManifestError("invalid replay tool name")
    return value


def _validate_schema(schema: object, label: str) -> Any:
    value = _canonical_value(schema, label)
    def visit(node: object) -> None:
        if type(node) is not dict or type(node.get("type")) is not str:
            raise ManifestError(f"invalid {label} schema")
        kind = node["type"]
        if kind in {"string", "integer", "boolean", "null"}:
            if set(node) != {"type"}:
                raise ManifestError(f"invalid {label} schema")
        elif kind == "array":
            if set(node) not in ({"type", "items"}, {"type", "items", "maxItems"}):
                raise ManifestError(f"invalid {label} schema")
            visit(node.get("items"))
            if "maxItems" in node:
                _integer(node["maxItems"], "schema maxItems", 10000)
        elif kind == "object":
            if set(node) != {"type", "properties", "required", "additionalProperties"}:
                raise ManifestError(f"invalid {label} schema")
            props = node["properties"]
            required = node["required"]
            if (type(props) is not dict or type(required) is not list
                    or node["additionalProperties"] is not False
                    or any(type(key) is not str or not key for key in props)):
                raise ManifestError(f"invalid {label} schema")
            if required != sorted(required) or len(set(required)) != len(required) or any(item not in props for item in required):
                raise ManifestError(f"invalid {label} schema")
            for child in props.values():
                visit(child)
        else:
            raise ManifestError(f"invalid {label} schema")
    visit(value)
    return value


def _validate_json_schema(value: object, schema: Any, label: str) -> None:
    kind = schema["type"]
    if kind == "string":
        if type(value) is not str:
            raise ManifestError(f"{label} schema violation")
    elif kind == "integer":
        if type(value) is not int:
            raise ManifestError(f"{label} schema violation")
    elif kind == "boolean":
        if type(value) is not bool:
            raise ManifestError(f"{label} schema violation")
    elif kind == "null":
        if value is not None:
            raise ManifestError(f"{label} schema violation")
    elif kind == "array":
        if type(value) is not list or ("maxItems" in schema and len(value) > schema["maxItems"]):
            raise ManifestError(f"{label} schema violation")
        for item in value:
            _validate_json_schema(item, schema["items"], label)
    else:
        if type(value) is not dict or set(value) - set(schema["properties"]):
            raise ManifestError(f"{label} schema violation")
        if any(name not in value for name in schema["required"]):
            raise ManifestError(f"{label} schema violation")
        for name, item in value.items():
            _validate_json_schema(item, schema["properties"][name], label)


def _fixture_pairs(spec: ReplayToolSpec) -> tuple[tuple[object, object], ...]:
    fixture = _strict_json(spec.fixture_bytes, "replay fixture")
    if (_canonical_bytes(fixture, "replay fixture") != spec.fixture_bytes or type(fixture) is not dict
            or set(fixture) != {"schema_version", "responses"} or fixture.get("schema_version") != 1
            or type(fixture.get("responses")) is not list or not fixture["responses"]
            or len(fixture["responses"]) > _MAX_FIXTURE_RESPONSES):
        raise ManifestError("invalid replay fixture")
    pairs: list[tuple[object, object]] = []
    seen: set[bytes] = set()
    for item in fixture["responses"]:
        if type(item) is not dict or set(item) != {"input", "output"}:
            raise ManifestError("invalid replay fixture")
        _validate_json_schema(item["input"], spec.input_schema, "fixture input")
        _validate_fixture_output(item["output"], spec.output_schema)
        key = _canonical_bytes(item["input"], "fixture input")
        if key in seen:
            raise ManifestError("duplicate replay fixture input")
        seen.add(key)
        pairs.append((key, _freeze_json(item["output"])))
    if not pairs:
        raise ManifestError("replay fixture has no responses")
    return tuple(pairs)


def _validate_fixture_output(value: object, schema: Any) -> None:
    """Allow the one timestamp placeholder only where a string is expected."""
    if value == "${virtual_clock_rfc3339}":
        if schema["type"] != "string":
            raise ManifestError("clock placeholder violates output schema")
        return
    kind = schema["type"]
    if kind == "object" and type(value) is dict:
        if set(value) - set(schema["properties"]) or any(name not in value for name in schema["required"]):
            raise ManifestError("fixture output schema violation")
        for name, item in value.items():
            _validate_fixture_output(item, schema["properties"][name])
        return
    if kind == "array" and type(value) is list:
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ManifestError("fixture output schema violation")
        for item in value:
            _validate_fixture_output(item, schema["items"])
        return
    _validate_json_schema(value, schema, "fixture output")


def issue_replay_tool_spec(name: str, input_schema: object, output_schema: object,
                           fixture_bytes: bytes, input_limit: int, output_limit: int,
                           *, clock: VirtualClock) -> ReplayToolSpec:
    """Issue a process-local receipt for a closed declarative fixture.

    This is evaluator setup, not an agent-facing tool.  There is deliberately
    no handler parameter, so a caller cannot self-attest an arbitrary callable
    as pure.
    """
    name = _validate_tool_name(name)
    if type(clock) is not VirtualClock or type(clock.now) is not datetime or clock.now.tzinfo is not UTC:
        raise ManifestError("replay tool receipt requires an exact UTC virtual clock")
    if type(fixture_bytes) is not bytes or len(fixture_bytes) > _MAX_FIXTURE_BYTES:
        raise ManifestError("replay fixture must be immutable bytes")
    input_schema = _validate_schema(input_schema, "input")
    output_schema = _validate_schema(output_schema, "output")
    input_limit = _integer(input_limit, "input byte limit", _MAX_OUTPUT_BYTES)
    output_limit = _integer(output_limit, "output byte limit", _MAX_OUTPUT_BYTES)
    capability = secrets.token_urlsafe(32)
    spec = ReplayToolSpec(name, input_schema, output_schema, fixture_bytes, input_limit, output_limit, capability)
    pairs = _fixture_pairs(spec)
    _SPEC_CAPABILITIES[capability] = (spec, _spec_snapshot(spec), pairs, clock.now)
    return spec


def _validate_spec_receipt(spec: object) -> ReplayToolSpec:
    try:
        if type(spec) is not ReplayToolSpec:
            raise ManifestError("invalid replay tool spec")
        receipt = _SPEC_CAPABILITIES.get(spec.capability)
        if receipt is None or receipt[0] is not spec or receipt[1] != _spec_snapshot(spec):
            raise ManifestError("replay tool capability is not evaluator-issued")
        _validate_tool_name(spec.name)
        if type(spec.fixture_bytes) is not bytes or not _HASH.fullmatch(spec.fixture_sha256):
            raise ManifestError("invalid replay fixture")
        _validate_schema(spec.input_schema, "input")
        _validate_schema(spec.output_schema, "output")
        _integer(spec.input_limit, "input byte limit", _MAX_OUTPUT_BYTES)
        _integer(spec.output_limit, "output byte limit", _MAX_OUTPUT_BYTES)
        if type(spec.fixture_bytes) is not bytes or len(spec.fixture_bytes) > _MAX_FIXTURE_BYTES:
            raise ManifestError("invalid replay fixture")
        return spec
    except ManifestError:
        raise
    except Exception as exc:
        raise ManifestError("invalid replay tool spec") from exc


class ReplayToolRegistry:
    """A one-way locked registry of evaluator-issued declarative fixtures."""

    def __init__(self) -> None:
        self._specs: dict[str, ReplayToolSpec] = {}
        self._locked = False
        self._capability: str | None = None
        self._locked_specs: tuple[ReplayToolSpec, ...] = ()
        self._digest: ReplayRegistryDigest | None = None

    def register(self, spec: ReplayToolSpec) -> "ReplayToolRegistry":
        if self._locked:
            raise ManifestError("replay registry is locked")
        checked = _validate_spec_receipt(spec)
        if checked.name in self._specs:
            raise ManifestError("duplicate replay tool")
        self._specs[checked.name] = checked
        return self

    def lock(self) -> "ReplayToolRegistry":
        if self._locked:
            return self
        try:
            specs = tuple(self._specs[name] for name in sorted(self._specs))
            for spec in specs:
                _validate_spec_receipt(spec)
            rendered = [{"name": spec.name, "input_schema": spec.input_schema,
                         "output_schema": spec.output_schema, "fixture_sha256": spec.fixture_sha256,
                         "input_limit": spec.input_limit, "output_limit": spec.output_limit}
                        for spec in specs]
            digest = ReplayRegistryDigest(1, _sha(_canonical_bytes({"schema_version": 1, "tools": rendered}, "replay registry")))
        except ManifestError:
            raise
        except Exception as exc:
            raise ManifestError("invalid replay registry") from exc
        self._digest = digest
        self._locked_specs = specs
        self._locked = True
        self._capability = secrets.token_urlsafe(32)
        _REGISTRY_CAPABILITIES[self._capability] = (self, specs, self._digest)
        return self

    @property
    def digest(self) -> ReplayRegistryDigest:
        self._validate_locked()
        assert self._digest is not None
        return self._digest

    @property
    def specs(self) -> tuple[ReplayToolSpec, ...]:
        self._validate_locked()
        return self._locked_specs

    def _validate_locked(self) -> None:
        if not self._locked or type(self._capability) is not str or type(self._digest) is not ReplayRegistryDigest:
            raise ManifestError("replay registry must be locked")
        expected = _REGISTRY_CAPABILITIES.get(self._capability)
        current = tuple(self._specs[name] for name in sorted(self._specs))
        if (expected is None or expected[0] is not self or expected[2] is not self._digest
                or len(expected[1]) != len(self._locked_specs)
                or any(left is not right for left, right in zip(expected[1], self._locked_specs, strict=True))
                or len(current) != len(self._locked_specs)
                or any(left is not right for left, right in zip(current, self._locked_specs, strict=True))):
            raise ManifestError("replay registry receipt mismatch")
        for spec in self._locked_specs:
            _validate_spec_receipt(spec)


def _cursor_encode(value: dict[str, object], key: bytes) -> str:
    payload = base64.urlsafe_b64encode(canonical_json_bytes(value)).decode("ascii").rstrip("=")
    mac = hmac.new(key, b"literal-replay-cursor-v1\0" + payload.encode("ascii"), hashlib.sha256).digest()
    return payload + "." + base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def _cursor_decode(value: object, expected: dict[str, object], key: bytes) -> int:
    if type(value) is not str or not value or len(value) > 4096:
        raise ManifestError("invalid replay cursor")
    try:
        if value.count(".") != 1:
            raise ValueError("invalid cursor framing")
        payload_text, mac_text = value.split(".", 1)
        padded = payload_text + "=" * (-len(payload_text) % 4)
        parsed = _strict_json(base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True), "replay cursor")
        mac = base64.b64decode((mac_text + "=" * (-len(mac_text) % 4)).encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError, base64.binascii.Error) as exc:
        raise ManifestError("invalid replay cursor") from exc
    if (_cursor_encode(parsed, key) != value or not hmac.compare_digest(
            mac, hmac.new(key, b"literal-replay-cursor-v1\0" + payload_text.encode("ascii"), hashlib.sha256).digest())
            or type(parsed) is not dict or set(parsed) != {*expected, "n"}
            or any(parsed.get(name) != item for name, item in expected.items())):
        raise ManifestError("stale or cross-operation replay cursor")
    n = parsed.get("n")
    if type(n) is not int or n < 0:
        raise ManifestError("invalid replay cursor")
    return n


def _public_value(value: object, *, bound: _BoundLayout, timestamps_must_be_clock: str | None = None) -> None:
    """Fail closed on private-looking keys, strings, and hidden control values."""
    if type(value) is str:
        folded = value.casefold()
        normalized = re.sub(r"[^a-z0-9]", "", folded)
        labels = (bound.case_id.casefold(), "r0", "r1", "r2", "oracle")
        if ((timestamps_must_be_clock is not None and ("/" in value or "\\" in value))
                or _PATH_TEXT.search(value) or _UUID.search(value) or _COMPACT_NATIVE.search(value)
                or _SECRET_TEXT.search(value) or _OPENAI_SECRET.search(value) or _PRIVATE_KEY.search(normalized)
                or any(re.search(rf"(?i)(?<![a-z0-9]){re.escape(label)}(?![a-z0-9])", value) for label in labels)
                or any(marker.casefold() in folded for marker in bound.private_markers)):
            raise ManifestError("replay result leaks private data")
        for stamp in _RFC3339_TEXT.findall(value):
            if timestamps_must_be_clock is not None and stamp != timestamps_must_be_clock:
                raise ManifestError("replay result exposes a non-virtual timestamp")
        return
    if type(value) is list:
        for item in value:
            _public_value(item, bound=bound, timestamps_must_be_clock=timestamps_must_be_clock)
        return
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or _PRIVATE_KEY.search(re.sub(r"[^a-z0-9]", "", key.casefold())):
                raise ManifestError("replay result leaks private metadata")
            _public_value(key, bound=bound, timestamps_must_be_clock=timestamps_must_be_clock)
            _public_value(item, bound=bound, timestamps_must_be_clock=timestamps_must_be_clock)
        return
    if value is not None and type(value) not in {int, bool}:
        raise ManifestError("invalid replay result type")


def _expand_clock(value: object, stamp: str) -> object:
    if value == "${virtual_clock_rfc3339}":
        return stamp
    if type(value) is list:
        return [_expand_clock(item, stamp) for item in value]
    if type(value) is dict:
        return {key: _expand_clock(item, stamp) for key, item in value.items()}
    return value


def _close_snapshots(snapshots: dict[tuple[str, str], object]) -> None:
    for handle in snapshots.values():
        try:
            handle.close()
        except Exception:
            # Cleanup must continue across every anonymous descriptor; the
            # original construction error is more useful than a close error.
            pass


def _dispose_core(capability: str, expected: weakref.ReferenceType["LiteralReplay"]) -> None:
    """Remove one exact core receipt and close its private snapshot handles."""
    receipt = _CORE_CAPABILITIES.get(capability)
    if receipt is None or receipt[0] is not expected:
        return
    _CORE_CAPABILITIES.pop(capability, None)
    _close_snapshots(receipt[1].snapshots)


class LiteralReplay:
    """Bounded literal operations over a sealed condition snapshot."""

    def __init__(self, state: _CoreState) -> None:
        capability = secrets.token_urlsafe(32)
        self._capability = capability
        self._bound = state.bound
        self._registry = None
        self._closed = False
        reference = weakref.ref(self, lambda ref, cap=capability: _dispose_core(cap, ref))
        _CORE_CAPABILITIES[capability] = (reference, state)

    def _state(self) -> _CoreState:
        capability = getattr(self, "_capability", None)
        receipt = _CORE_CAPABILITIES.get(capability) if type(capability) is str else None
        if receipt is None or receipt[0]() is not self or type(receipt[1]) is not _CoreState:
            raise ManifestError("replay core capability is not evaluator-issued")
        return receipt[1]

    def close(self) -> None:
        """Dispose the evaluator-private anonymous snapshots for this core."""
        capability = getattr(self, "_capability", None)
        receipt = _CORE_CAPABILITIES.get(capability) if type(capability) is str else None
        if receipt is None:
            if getattr(self, "_closed", False) is True:
                return
            raise ManifestError("replay core capability is not evaluator-issued")
        if receipt[0]() is not self:
            raise ManifestError("cannot close another replay core")
        # Remove the exact capability before closing descriptors, so re-entrant
        # or post-close calls cannot observe a partly disposed state.
        _dispose_core(capability, receipt[0])
        self._closed = True

    def __enter__(self) -> "LiteralReplay":
        self._state()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        self.close()
        return False

    @property
    def registry_digest(self) -> ReplayRegistryDigest:
        return self._state().registry_digest

    def _area(self, area: object) -> str:
        state = self._state()
        if type(area) is not str or area not in _AREAS or (area == "history" and state.bound.condition != "R1"):
            raise ManifestError("invalid replay area")
        return area

    def _cursor(self, operation: str, area: str, query: str, prefix: str, limit: int, after: object) -> int:
        state = self._state()
        expected = {"v": 1, "s": state.snapshot_sha256, "o": operation, "a": area,
                    "q": _sha(query.encode("utf-8")), "p": prefix, "l": limit}
        return 0 if after is None else _cursor_decode(after, expected, state.cursor_key)

    def _next(self, operation: str, area: str, query: str, prefix: str, limit: int, n: int) -> str:
        state = self._state()
        return _cursor_encode({"v": 1, "s": state.snapshot_sha256, "o": operation, "a": area,
                               "q": _sha(query.encode("utf-8")), "p": prefix, "l": limit, "n": n}, state.cursor_key)

    def list_files(self, area: object, prefix: object = "", after: object = None, limit: object = 100) -> ReplayEnvelope:
        area = self._area(area)
        prefix = _safe_relative(prefix, "prefix", allow_empty=True)
        limit = _integer(limit, "list limit", _MAX_LIST_LIMIT)
        start = self._cursor("list", area, "", prefix, limit, after)
        state = self._state()
        entries = tuple(entry for entry in state.by_area[area] if not prefix or entry.path.startswith(prefix))
        if start > len(entries):
            raise ManifestError("invalid replay cursor")
        items: list[dict[str, object]] = []
        index = start
        while index < len(entries) and len(items) < limit:
            entry = entries[index]
            item = {"evidence_id": entry.evidence_id, "path": entry.path, "size": entry.size, "sha256": entry.sha256}
            if len(canonical_json_bytes({"schema_version": 1, "items": [*items, item], "truncated": True, "next": "x"})) > _MAX_OUTPUT_BYTES:
                break
            items.append(item)
            index += 1
        truncated = index < len(entries)
        next_value = self._next("list", area, "", prefix, limit, index) if truncated else None
        return ReplayEnvelope(1, tuple(items), truncated, next_value)

    def read_file(self, area: object, path: object, start_byte: object = 0, max_bytes: object = _MAX_READ_BYTES) -> ReplayRead:
        area = self._area(area)
        path = _safe_relative(path, "read")
        if type(start_byte) is not int or start_byte < 0:
            raise ManifestError("invalid read start byte")
        max_bytes = _integer(max_bytes, "read byte limit", _MAX_READ_BYTES)
        state = self._state()
        entry = next((item for item in state.by_area[area] if item.path == path), None)
        if entry is None:
            raise ManifestError("replay file is not allowlisted")
        if start_byte > entry.size:
            raise ManifestError("invalid read start byte")
        handle = state.snapshots.get((area, entry.path))
        if handle is None:
            raise ManifestError("missing replay snapshot")
        fd = handle.fileno()
        try:
            if start_byte == entry.size:
                return ReplayRead(1, entry.evidence_id, entry.path, "", start_byte, start_byte, True, None)
            if start_byte and os.pread(fd, 1, start_byte)[0] & 0xC0 == 0x80:
                raise ManifestError("read start is not a UTF-8 boundary")
            data = os.pread(fd, min(max_bytes + 3, entry.size - start_byte), start_byte)
        finally:
            pass
        end = min(len(data), max_bytes)
        while end and _decode_or_none(data[:end]) is None:
            end -= 1
        if end == 0:
            raise ManifestError("read byte limit cannot include one complete UTF-8 code point")
        text = data[:end].decode("utf-8")
        end_byte = start_byte + end
        return ReplayRead(1, entry.evidence_id, entry.path, text, start_byte, end_byte,
                          end_byte == entry.size, None if end_byte == entry.size else end_byte)

    def search_text(self, area: object, query: object, path_prefix: object = "", after: object = None,
                    limit: object = 50) -> ReplayEnvelope:
        area = self._area(area)
        query = _safe_text(query, "search query", _MAX_QUERY)
        prefix = _safe_relative(path_prefix, "path prefix", allow_empty=True)
        limit = _integer(limit, "search limit", _MAX_SEARCH_LIMIT)
        start = self._cursor("search", area, query, prefix, limit, after)
        needle = query.encode("utf-8")
        items: list[dict[str, object]] = []
        ordinal = 0
        next_ordinal: int | None = None
        state = self._state()
        for entry in state.by_area[area]:
            if prefix and not entry.path.startswith(prefix):
                continue
            handle = state.snapshots.get((area, entry.path))
            if handle is None:
                raise ManifestError("missing replay snapshot")
            fd = handle.fileno()
            try:
                position = 0
                newline_before = 0
                carry = b""
                while True:
                    chunk = os.pread(fd, _SCAN_BLOCK, position)
                    if not chunk:
                        break
                    data = carry + chunk
                    base = position - len(carry)
                    minimum = 0 if position == 0 else position - len(needle) + 1
                    offset = data.find(needle)
                    while offset >= 0:
                        byte_offset = base + offset
                        if byte_offset >= minimum:
                            if ordinal >= start:
                                preview_bytes = os.pread(fd, _PREVIEW_BYTES + 3, byte_offset)
                                preview = _trim_utf8(preview_bytes, _PREVIEW_BYTES)
                                item = {"evidence_id": entry.evidence_id, "path": entry.path,
                                        "byte_offset": byte_offset,
                                        "line": newline_before - carry.count(b"\n") + data[:offset].count(b"\n") + 1,
                                        "preview": preview}
                                candidate = {"schema_version": 1, "items": [*items, item], "truncated": True, "next": "x"}
                                if len(items) >= limit or len(canonical_json_bytes(candidate)) > _MAX_OUTPUT_BYTES:
                                    next_ordinal = ordinal
                                    break
                                # This is a bounded literal excerpt from an already
                                # sealed/sanitized corpus file, not a registry result.
                                # Keep it byte-faithful: corpus text may legitimately
                                # discuss paths, tokens, roots, or native sessions.
                                items.append(item)
                            ordinal += 1
                        offset = data.find(needle, offset + 1)
                    if next_ordinal is not None:
                        break
                    position += len(chunk)
                    newline_before += chunk.count(b"\n")
                    carry = data[-(len(needle) - 1):] if len(needle) > 1 else b""
            finally:
                pass
            if next_ordinal is not None:
                break
        if start > ordinal and next_ordinal is None:
            raise ManifestError("invalid replay cursor")
        truncated = next_ordinal is not None
        next_value = self._next("search", area, query, prefix, limit, next_ordinal) if truncated else None
        return ReplayEnvelope(1, tuple(items), truncated, next_value)

    def current_time(self) -> ReplayTime:
        state = self._state()
        return ReplayTime(1, _stamp(state.bound.t0), int(state.bound.t0.timestamp()))

    def invoke(self, tool: object, value: object) -> ReplayInvocation:
        if type(tool) is not str:
            raise ManifestError("unknown replay tool")
        state = self._state()
        spec = state.specs.get(tool)
        if spec is None:
            raise ManifestError("unknown replay tool")
        input_value = _canonical_value(value, "replay input")
        encoded = canonical_json_bytes(input_value)
        if len(encoded) > spec.input_limit:
            raise ManifestError("replay input exceeds byte limit")
        _validate_json_schema(input_value, _thaw_json(spec.input_schema), "replay input")
        output: object | None = None
        for fixture_input, fixture_output in spec.pairs:
            if fixture_input == encoded:
                output = _expand_clock(_thaw_json(fixture_output), _stamp(state.bound.t0))
                break
        if output is None:
            raise ManifestError("replay fixture has no matching input")
        _validate_json_schema(output, _thaw_json(spec.output_schema), "replay output")
        if len(canonical_json_bytes(output)) > spec.output_limit:
            raise ManifestError("replay output exceeds byte limit")
        _public_value(output, bound=state.bound, timestamps_must_be_clock=_stamp(state.bound.t0))
        result = ReplayInvocation(1, tool, output)
        if len(canonical_json_bytes(result.canonical())) > _MAX_OUTPUT_BYTES:
            raise ManifestError("replay invocation envelope exceeds byte limit")
        return result


def _decode_or_none(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _trim_utf8(data: bytes, maximum: int) -> str:
    end = min(len(data), maximum)
    while end and _decode_or_none(data[:end]) is None:
        end -= 1
    return data[:end].decode("utf-8")


def _entries_from_visible_snapshots(bound: _BoundLayout, inventory: dict[str, dict[str, object]],
                                    expected_inputs: dict[str, tuple[str, str, str]],
                                    snapshots: dict[str, object]) -> tuple[_FileEntry, ...]:
    """Build public file entries from the admitted artifact-map snapshot only."""
    map_handle = snapshots.get("artifact-map.json")
    if map_handle is None:
        raise ManifestError("visible replay artifact map is missing")
    map_size = os.fstat(map_handle.fileno()).st_size
    raw = os.pread(map_handle.fileno(), map_size, 0)
    mapping = _strict_json(raw, "artifact map")
    if _canonical_bytes(mapping, "artifact map") != raw or type(mapping) is not dict:
        raise ManifestError("invalid artifact map")
    entries: list[_FileEntry] = []
    for artifact_id, item in mapping.items():
        if type(artifact_id) is not str or not _IDENTIFIER.fullmatch(artifact_id) or _UUID.fullmatch(artifact_id):
            raise ManifestError("invalid artifact map evidence id")
        if type(item) is not dict or set(item) != {"evidence_id", "path", "size", "sha256", "source_adapter", "area"}:
            raise ManifestError("invalid artifact map entry")
        if (item["evidence_id"] != artifact_id or type(item["path"]) is not str
                or type(item["source_adapter"]) is not str or type(item["area"]) is not str):
            raise ManifestError("invalid artifact map entry")
        disk_relpath = _safe_relative(item["path"], "artifact map")
        if not (disk_relpath.startswith("task/") or disk_relpath.startswith("history/")):
            raise ManifestError("artifact map path is outside agent roots")
        if disk_relpath.startswith("history/") and bound.condition != "R1":
            raise ManifestError("non-R1 layout exposes raw history")
        size = item["size"]
        digest = item["sha256"]
        if type(size) is not int or size < 0 or type(digest) is not str or not _HASH.fullmatch(digest):
            raise ManifestError("invalid artifact map entry")
        handle = snapshots.get(disk_relpath)
        expected = inventory.get("agent/" + disk_relpath)
        expected_input = expected_inputs.get("agent/" + disk_relpath)
        if (handle is None or expected is None or expected.get("type") != "file" or expected.get("sha256") != digest
                or expected_input is None or expected_input[0] != digest or expected_input[1] != artifact_id):
            raise ManifestError("artifact map does not match visible inventory")
        info = os.fstat(handle.fileno())
        if info.st_size != size:
            raise ManifestError("artifact map size does not match visible snapshot")
        area = item["area"]
        if disk_relpath.startswith("history/"):
            if area != "history" or bound.condition != "R1":
                raise ManifestError("artifact map history area is invalid")
            public = disk_relpath.removeprefix("history/")
        else:
            if area not in {"task", "repository"}:
                raise ManifestError("artifact map task area is invalid")
            public = disk_relpath.removeprefix("task/")
        entries.append(_FileEntry(area, artifact_id, _safe_relative(public, "public"), disk_relpath,
                                  size, digest, info.st_dev, info.st_ino, info.st_mtime_ns))
    if len({(item.area, item.path) for item in entries}) != len(entries):
        raise ManifestError("duplicate replay file path")
    return tuple(sorted(entries, key=lambda item: (item.area, item.path)))


def _layout_inventory(payload: object, layout: ConditionLayout) -> dict[str, dict[str, object]]:
    """Validate the externally sealed, canonical visible-layout inventory."""
    required = {"schema_version", "condition", "lock_sha256", "manifest_sha256", "case_id", "t0",
                "prompt_sha256", "prompt_source_record_sha256", "profile_hash", "sealed", "files"}
    if type(payload) is not dict or set(payload) != required:
        raise ManifestError("invalid sealed replay layout control")
    expected = {
        "schema_version": 1, "condition": layout.condition, "lock_sha256": layout.lock_sha256,
        "manifest_sha256": layout.manifest_sha256, "case_id": layout.case_id,
        "t0": _stamp(layout.t0), "prompt_sha256": layout.prompt_sha256,
        "prompt_source_record_sha256": list(layout.prompt_source_record_sha256),
        "profile_hash": layout.profile_hash, "sealed": True,
    }
    if any(payload.get(name) != value for name, value in expected.items()) or type(payload["files"]) is not dict:
        raise ManifestError("sealed replay layout control mismatch")
    inventory: dict[str, dict[str, object]] = {}
    for relpath, entry in payload["files"].items():
        if type(relpath) is not str or (relpath != "." and _safe_relative(relpath, "layout inventory") != relpath):
            raise ManifestError("invalid sealed replay inventory path")
        if type(entry) is not dict or type(entry.get("type")) is not str or type(entry.get("mode")) is not int or isinstance(entry.get("mode"), bool):
            raise ManifestError("invalid sealed replay inventory entry")
        if entry["mode"] < 0 or entry["mode"] > 0o777:
            raise ManifestError("invalid sealed replay inventory mode")
        if entry["type"] == "directory":
            if set(entry) != {"type", "mode"}:
                raise ManifestError("invalid sealed replay inventory entry")
        elif entry["type"] == "file":
            allowed = {"type", "mode"} if relpath == "LAYOUT.json" else {"type", "mode", "sha256"}
            if set(entry) != allowed or ("sha256" in entry and (type(entry["sha256"]) is not str or not _HASH.fullmatch(entry["sha256"]))):
                raise ManifestError("invalid sealed replay inventory entry")
        else:
            raise ManifestError("invalid sealed replay inventory entry")
        inventory[relpath] = dict(entry)
    if inventory.get(".", {}).get("type") != "directory" or inventory.get("agent", {}).get("type") != "directory" or inventory.get("LAYOUT.json", {}).get("type") != "file":
        raise ManifestError("sealed replay inventory lacks visible roots")
    return inventory


def _expected_visible_inputs(layout: ConditionLayout) -> dict[str, tuple[str, str, str]]:
    """Extract the immutable Task3 capability-bound public agent file set."""
    if type(layout.expected_inputs) is not tuple or not layout.expected_inputs:
        raise ManifestError("invalid materialized replay inputs")
    visible: dict[str, tuple[str, str, str]] = {}
    relpaths: set[str] = set()
    artifact_ids: set[str] = set()
    for item in layout.expected_inputs:
        if type(item) is not tuple or len(item) != 4:
            raise ManifestError("invalid materialized replay input")
        relpath, digest, artifact_id, placement = item
        if (type(relpath) is not str or _safe_relative(relpath, "materialized input") != relpath
                or type(digest) is not str or not _HASH.fullmatch(digest)
                or type(artifact_id) is not str or not _IDENTIFIER.fullmatch(artifact_id)
                or type(placement) is not str or placement not in {"task", "history", "oracle_history", "generated"}
                or relpath in relpaths or artifact_id in artifact_ids):
            raise ManifestError("invalid materialized replay input")
        relpaths.add(relpath)
        artifact_ids.add(artifact_id)
        if relpath.startswith("agent/"):
            visible[relpath] = (digest, artifact_id, placement)
    if "agent/artifact-map.json" not in visible or visible["agent/artifact-map.json"][1:] != ("generated-artifact-map", "generated"):
        raise ManifestError("materialized replay artifact map is not capability-bound")
    return visible


def _validate_visible_inventory(inventory: dict[str, dict[str, object]], expected_inputs: dict[str, tuple[str, str, str]]) -> None:
    visible_files = {path: entry.get("sha256") for path, entry in inventory.items()
                     if path.startswith("agent/") and entry.get("type") == "file"}
    expected_hashes = {path: item[0] for path, item in expected_inputs.items()}
    if visible_files != expected_hashes:
        raise ManifestError("sealed replay visible file inventory does not match capability inputs")
    expected_dirs = {"agent"}
    for relpath in expected_inputs:
        parent = relpath.rsplit("/", 1)[0]
        while parent != "agent":
            expected_dirs.add(parent)
            parent = parent.rsplit("/", 1)[0]
    visible_dirs = {path for path, entry in inventory.items()
                    if path == "agent" or (path.startswith("agent/") and entry.get("type") == "directory")}
    if visible_dirs != expected_dirs:
        raise ManifestError("sealed replay visible directory inventory does not match capability inputs")


def _admit_visible_layout(layout: ConditionLayout) -> tuple[_BoundLayout, dict[str, dict[str, object]], dict[str, tuple[str, str, str]]]:
    """Admit one materialized layout without rereading Task3 private inputs."""
    if type(layout) is not ConditionLayout:
        raise ManifestError("invalid replay layout")
    if (type(layout.condition) is not str or layout.condition not in {"R0", "R1", "R2", "oracle"}
            or layout.sealed is not True or type(layout.seal_sha256) is not str or not _HASH.fullmatch(layout.seal_sha256)
            or type(layout.lock_sha256) is not str or not _HASH.fullmatch(layout.lock_sha256)
            or type(layout.manifest_sha256) is not str or not _HASH.fullmatch(layout.manifest_sha256)
            or type(layout.prompt_sha256) is not str or not _HASH.fullmatch(layout.prompt_sha256)
            or type(layout.case_id) is not str or not _IDENTIFIER.fullmatch(layout.case_id)
            or type(layout.materialization_capability) is not str
            or layout.agent_root != layout.root / "agent" or layout.builder_root != layout.root / "builder"
            or layout.service_root != layout.root / "service"):
        raise ManifestError("invalid sealed replay layout identity")
    _stamp(layout.t0)
    if ((layout.condition in {"R0", "R1"} and layout.profile_hash is not None)
            or (layout.condition in {"R2", "oracle"} and (type(layout.profile_hash) is not str or not _HASH.fullmatch(layout.profile_hash)))):
        raise ManifestError("invalid sealed replay profile")
    if (_LOCK_CAPABILITIES.get(layout.materialization_capability) is None
            or _layout_capability_snapshot(layout) not in _MATERIALIZATION_CAPABILITIES.get(layout.materialization_capability, set())):
        raise ManifestError("layout lacks a materialization capability")
    expected_inputs = _expected_visible_inputs(layout)
    layout_fd = _open_regular(Path(str(layout.root)), "LAYOUT.json")
    try:
        layout_info = os.fstat(layout_fd)
        layout_bytes = _read_fd(layout_fd)
    finally:
        os.close(layout_fd)
    if _sha(layout_bytes) != layout.seal_sha256:
        raise ManifestError("sealed replay layout external hash mismatch")
    payload = _strict_json(layout_bytes, "LAYOUT")
    if _canonical_bytes(payload, "LAYOUT") != layout_bytes:
        raise ManifestError("sealed replay layout is not canonical")
    inventory = _layout_inventory(payload, layout)
    if not stat.S_ISREG(layout_info.st_mode) or stat.S_IMODE(layout_info.st_mode) != inventory["LAYOUT.json"]["mode"]:
        raise ManifestError("sealed replay LAYOUT mode changed")
    _validate_visible_inventory(inventory, expected_inputs)
    root_fd = _open_root(Path(str(layout.root)))
    try:
        root_info = os.fstat(root_fd)
        agent_fd = os.open("agent", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        try:
            agent_info = os.fstat(agent_fd)
        finally:
            os.close(agent_fd)
    except OSError as exc:
        raise ManifestError("sealed replay visible root is unsafe") from exc
    finally:
        os.close(root_fd)
    if (not stat.S_ISDIR(root_info.st_mode) or not stat.S_ISDIR(agent_info.st_mode)
            or stat.S_IMODE(root_info.st_mode) != inventory["."]["mode"]
            or stat.S_IMODE(agent_info.st_mode) != inventory["agent"]["mode"]):
        raise ManifestError("sealed replay visible root changed")
    markers = (str(layout.root), str(layout.agent_root), str(layout.builder_root), str(layout.service_root),
               str(layout.locked_root), layout.case_id)
    bound = _BoundLayout(Path(str(layout.root)), Path(str(layout.agent_root)), _sha(layout_bytes),
                         root_info.st_dev, root_info.st_ino, agent_info.st_dev, agent_info.st_ino,
                         layout.condition, layout.case_id, layout.t0, markers)
    return bound, inventory, expected_inputs


def _snapshot_visible_agent(bound: _BoundLayout, inventory: dict[str, dict[str, object]]) -> dict[str, object]:
    """Enumerate and copy exactly the agent-visible sealed files once."""
    expected = {path: entry for path, entry in inventory.items() if path == "agent" or path.startswith("agent/")}
    actual: set[str] = set()
    snapshots: dict[str, object] = {}

    def copy_regular(parent_fd: int, name: str, relpath: str, entry: dict[str, object]) -> None:
        try:
            source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        except OSError as exc:
            raise ManifestError("unsafe visible replay file") from exc
        handle = tempfile.TemporaryFile(mode="w+b")
        digest = hashlib.sha256()
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != entry["mode"]:
                raise ManifestError("sealed replay layout visible file type or mode changed")
            try:
                while block := os.read(source, _SCAN_BLOCK):
                    digest.update(block)
                    decoder.decode(block, final=False)
                    handle.write(block)
                decoder.decode(b"", final=True)
            except UnicodeDecodeError as exc:
                raise ManifestError("replay file is not strict UTF-8") from exc
            if digest.hexdigest() != entry["sha256"]:
                raise ManifestError("sealed replay layout visible file bytes changed")
            handle.flush()
            handle.seek(0)
            snapshots[relpath.removeprefix("agent/")] = handle
        except BaseException:
            handle.close()
            raise
        finally:
            os.close(source)

    def walk(directory_fd: int, relpath: str) -> None:
        actual.add(relpath)
        entry = expected.get(relpath)
        info = os.fstat(directory_fd)
        if entry is None or entry.get("type") != "directory" or stat.S_IMODE(info.st_mode) != entry["mode"]:
            raise ManifestError("sealed replay layout visible directory inventory mismatch")
        with os.scandir(directory_fd) as children:
            for child in children:
                child_relpath = f"{relpath}/{child.name}"
                child_entry = expected.get(child_relpath)
                try:
                    child_info = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise ManifestError("unsafe visible replay node") from exc
                if child_entry is None:
                    raise ManifestError("sealed replay layout has an extra visible node")
                if stat.S_ISDIR(child_info.st_mode):
                    try:
                        child_fd = os.open(child.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
                    except OSError as exc:
                        raise ManifestError("unsafe visible replay directory") from exc
                    try:
                        walk(child_fd, child_relpath)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(child_info.st_mode):
                    actual.add(child_relpath)
                    if child_entry.get("type") != "file":
                        raise ManifestError("sealed replay layout visible file inventory mismatch")
                    copy_regular(directory_fd, child.name, child_relpath, child_entry)
                else:
                    raise ManifestError("sealed replay layout visible node is not regular")

    root_fd = _open_root(bound.root)
    try:
        agent_fd = os.open("agent", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        try:
            walk(agent_fd, "agent")
        finally:
            os.close(agent_fd)
    except OSError as exc:
        raise ManifestError("unsafe visible replay root") from exc
    finally:
        os.close(root_fd)
    if actual != set(expected):
        raise ManifestError("sealed replay layout is missing a visible node")
    return snapshots


def _runtime_specs(registry: ReplayToolRegistry, t0: datetime) -> dict[str, _RuntimeSpec]:
    specs: dict[str, _RuntimeSpec] = {}
    for spec in registry.specs:
        receipt = _SPEC_CAPABILITIES.get(spec.capability)
        if receipt is None or receipt[0] is not spec or receipt[3] != t0:
            raise ManifestError("replay tool receipt clock does not match sealed T0")
        specs[spec.name] = _RuntimeSpec(spec.name, _freeze_json(spec.input_schema),
                                        _freeze_json(spec.output_schema), receipt[2],
                                        spec.input_limit, spec.output_limit)
    return specs


def build_replay_core(layout: ConditionLayout, clock: VirtualClock, registry: ReplayToolRegistry) -> LiteralReplay:
    """Bind a closed file/fixture interface to one externally sealed layout."""
    if type(layout) is not ConditionLayout:
        raise ManifestError("invalid replay layout")
    if type(clock) is not VirtualClock or type(clock.now) is not datetime or clock.now.tzinfo is not UTC or clock.now != layout.t0:
        raise ManifestError("replay clock does not equal sealed T0")
    if type(registry) is not ReplayToolRegistry:
        raise ManifestError("invalid replay registry")
    registry._validate_locked()
    bound, inventory, expected_inputs = _admit_visible_layout(layout)
    # All registry receipts and T0 bindings are checked before opening any
    # payload descriptor.  A bad tool setup must never allocate a snapshot.
    specs = _runtime_specs(registry, bound.t0)
    registry_digest = registry.digest
    snapshots: dict[tuple[str, str], object] = {}
    visible_snapshots: dict[str, object] = {}
    try:
        visible_snapshots = _snapshot_visible_agent(bound, inventory)
        entries = _entries_from_visible_snapshots(bound, inventory, expected_inputs, visible_snapshots)
        for entry in entries:
            handle = visible_snapshots.pop(entry.disk_relpath, None)
            if handle is None:
                raise ManifestError("visible replay snapshot is missing")
            snapshots[(entry.area, entry.path)] = handle
        _close_snapshots(visible_snapshots)
        visible_snapshots = {}
        snapshot = _sha(_canonical_bytes({
            "layout": bound.layout_control_sha256,
            "entries": [{"area": item.area, "evidence_id": item.evidence_id, "path": item.path,
                         "size": item.size, "sha256": item.sha256, "device": item.device, "inode": item.inode,
                         "mtime_ns": item.mtime_ns} for item in entries],
            "registry": registry_digest.sha256,
            "clock": _stamp(bound.t0),
        }, "replay snapshot"))
        by_area = {area: tuple(entry for entry in entries if entry.area == area) for area in _AREAS}
        state = _CoreState(bound, entries, by_area, snapshots, specs, registry_digest,
                           snapshot, secrets.token_bytes(32))
        core = LiteralReplay(state)
        snapshots = {}
        return core
    except BaseException:
        _close_snapshots(visible_snapshots)
        _close_snapshots(snapshots)
        raise
