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
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import unicodedata
from typing import Any, Mapping

from .bundle import ConditionLayout, _verify_layout_lock_binding, verify_layout_hash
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
_PREVIEW_BYTES = 240
_SCAN_BLOCK = 65536
_SPEC_CAPABILITIES: dict[str, tuple[object, ...]] = {}
_REGISTRY_CAPABILITIES: dict[str, tuple[object, ...]] = {}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp(value: datetime) -> str:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() != UTC.utcoffset(value)):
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
        data = canonical_json_bytes(value)
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"invalid {label} JSON value") from exc
    return _strict_json(data, label)


def _integer(value: object, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
        raise ManifestError(f"invalid {label}")
    return value


def _safe_relative(value: object, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not allow_empty):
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
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > maximum:
        raise ManifestError(f"invalid {label}")
    if "\0" in value or unicodedata.normalize("NFC", value) != value:
        raise ManifestError(f"invalid {label}")
    return value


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
        final = os.open(relpath.split("/")[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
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
    return (spec.name, canonical_json_bytes(spec.input_schema), canonical_json_bytes(spec.output_schema),
            spec.fixture_bytes, spec.fixture_sha256, spec.input_limit, spec.output_limit)


def _validate_tool_name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:[._][a-z0-9]+)*", value):
        raise ManifestError("invalid replay tool name")
    return value


def _validate_schema(schema: object, label: str) -> Any:
    value = _canonical_value(schema, label)
    def visit(node: object) -> None:
        if not isinstance(node, dict) or not isinstance(node.get("type"), str):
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
            if (not isinstance(props, dict) or not isinstance(required, list)
                    or node["additionalProperties"] is not False
                    or any(not isinstance(key, str) or not key for key in props)):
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
        if not isinstance(value, str):
            raise ManifestError(f"{label} schema violation")
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ManifestError(f"{label} schema violation")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise ManifestError(f"{label} schema violation")
    elif kind == "null":
        if value is not None:
            raise ManifestError(f"{label} schema violation")
    elif kind == "array":
        if not isinstance(value, list) or ("maxItems" in schema and len(value) > schema["maxItems"]):
            raise ManifestError(f"{label} schema violation")
        for item in value:
            _validate_json_schema(item, schema["items"], label)
    else:
        if not isinstance(value, dict) or set(value) - set(schema["properties"]):
            raise ManifestError(f"{label} schema violation")
        if any(name not in value for name in schema["required"]):
            raise ManifestError(f"{label} schema violation")
        for name, item in value.items():
            _validate_json_schema(item, schema["properties"][name], label)


def _fixture_pairs(spec: ReplayToolSpec) -> tuple[tuple[object, object], ...]:
    fixture = _strict_json(spec.fixture_bytes, "replay fixture")
    if not isinstance(fixture, dict) or set(fixture) != {"schema_version", "responses"} or fixture.get("schema_version") != 1 or not isinstance(fixture.get("responses"), list):
        raise ManifestError("invalid replay fixture")
    pairs: list[tuple[object, object]] = []
    seen: set[bytes] = set()
    for item in fixture["responses"]:
        if not isinstance(item, dict) or set(item) != {"input", "output"}:
            raise ManifestError("invalid replay fixture")
        _validate_json_schema(item["input"], spec.input_schema, "fixture input")
        _validate_fixture_output(item["output"], spec.output_schema)
        key = canonical_json_bytes(item["input"])
        if key in seen:
            raise ManifestError("duplicate replay fixture input")
        seen.add(key)
        pairs.append((item["input"], item["output"]))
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
    if kind == "object" and isinstance(value, dict):
        if set(value) - set(schema["properties"]) or any(name not in value for name in schema["required"]):
            raise ManifestError("fixture output schema violation")
        for name, item in value.items():
            _validate_fixture_output(item, schema["properties"][name])
        return
    if kind == "array" and isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ManifestError("fixture output schema violation")
        for item in value:
            _validate_fixture_output(item, schema["items"])
        return
    _validate_json_schema(value, schema, "fixture output")


def issue_replay_tool_spec(name: str, input_schema: object, output_schema: object,
                           fixture_bytes: bytes, input_limit: int, output_limit: int) -> ReplayToolSpec:
    """Issue a process-local receipt for a closed declarative fixture.

    This is evaluator setup, not an agent-facing tool.  There is deliberately
    no handler parameter, so a caller cannot self-attest an arbitrary callable
    as pure.
    """
    name = _validate_tool_name(name)
    if type(fixture_bytes) is not bytes:
        raise ManifestError("replay fixture must be immutable bytes")
    input_schema = _validate_schema(input_schema, "input")
    output_schema = _validate_schema(output_schema, "output")
    input_limit = _integer(input_limit, "input byte limit", _MAX_OUTPUT_BYTES)
    output_limit = _integer(output_limit, "output byte limit", _MAX_OUTPUT_BYTES)
    capability = secrets.token_urlsafe(32)
    spec = ReplayToolSpec(name, input_schema, output_schema, fixture_bytes, input_limit, output_limit, capability)
    _fixture_pairs(spec)
    _SPEC_CAPABILITIES[capability] = _spec_snapshot(spec)
    return spec


def _validate_spec_receipt(spec: object) -> ReplayToolSpec:
    if type(spec) is not ReplayToolSpec:
        raise ManifestError("invalid replay tool spec")
    if _SPEC_CAPABILITIES.get(spec.capability) != _spec_snapshot(spec):
        raise ManifestError("replay tool capability is not evaluator-issued")
    _validate_tool_name(spec.name)
    if type(spec.fixture_bytes) is not bytes or not _HASH.fullmatch(spec.fixture_sha256):
        raise ManifestError("invalid replay fixture")
    _validate_schema(spec.input_schema, "input")
    _validate_schema(spec.output_schema, "output")
    _integer(spec.input_limit, "input byte limit", _MAX_OUTPUT_BYTES)
    _integer(spec.output_limit, "output byte limit", _MAX_OUTPUT_BYTES)
    _fixture_pairs(spec)
    return spec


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
        specs = tuple(self._specs[name] for name in sorted(self._specs))
        rendered = [{"name": spec.name, "input_schema": spec.input_schema,
                     "output_schema": spec.output_schema, "fixture_sha256": spec.fixture_sha256,
                     "input_limit": spec.input_limit, "output_limit": spec.output_limit}
                    for spec in specs]
        self._digest = ReplayRegistryDigest(1, _sha(canonical_json_bytes({"schema_version": 1, "tools": rendered})))
        self._locked_specs = specs
        self._locked = True
        self._capability = secrets.token_urlsafe(32)
        _REGISTRY_CAPABILITIES[self._capability] = (id(self), tuple(_spec_snapshot(spec) for spec in specs), self._digest.sha256)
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
        if not self._locked or not isinstance(self._capability, str) or self._digest is None:
            raise ManifestError("replay registry must be locked")
        expected = _REGISTRY_CAPABILITIES.get(self._capability)
        actual = (id(self), tuple(_spec_snapshot(spec) for spec in self._locked_specs), self._digest.sha256)
        if expected != actual or tuple(self._specs[name] for name in sorted(self._specs)) != self._locked_specs:
            raise ManifestError("replay registry receipt mismatch")
        for spec in self._locked_specs:
            _validate_spec_receipt(spec)


def _cursor_encode(value: dict[str, object]) -> str:
    return base64.urlsafe_b64encode(canonical_json_bytes(value)).decode("ascii").rstrip("=")


def _cursor_decode(value: object, expected: dict[str, object]) -> int:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ManifestError("invalid replay cursor")
    try:
        padded = value + "=" * (-len(value) % 4)
        parsed = _strict_json(base64.urlsafe_b64decode(padded.encode("ascii")), "replay cursor")
    except (ValueError, UnicodeEncodeError) as exc:
        raise ManifestError("invalid replay cursor") from exc
    if not isinstance(parsed, dict) or set(parsed) != {*expected, "n"} or any(parsed.get(key) != item for key, item in expected.items()):
        raise ManifestError("stale or cross-operation replay cursor")
    n = parsed.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ManifestError("invalid replay cursor")
    return n


def _public_value(value: object, *, case_id: str, condition: str, timestamps_must_be_clock: str | None = None) -> None:
    if isinstance(value, str):
        if (value.startswith("/") or re.match(r"^[A-Za-z]:", value) or _UUID.search(value)
                or case_id in value or any(label in value for label in ("R0", "R1", "R2", "oracle"))
                or re.search(r"(?i)\bsecret\b", value)):
            raise ManifestError("replay result leaks private data")
        if timestamps_must_be_clock is not None and _TIMESTAMP.fullmatch(value) and value != timestamps_must_be_clock:
            raise ManifestError("replay result exposes a non-virtual timestamp")
    elif isinstance(value, list):
        for item in value:
            _public_value(item, case_id=case_id, condition=condition, timestamps_must_be_clock=timestamps_must_be_clock)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in {"session_id", "native_session_id", "condition", "case_id", "root", "path_abs"}:
                raise ManifestError("replay result leaks private metadata")
            _public_value(key, case_id=case_id, condition=condition, timestamps_must_be_clock=timestamps_must_be_clock)
            _public_value(item, case_id=case_id, condition=condition, timestamps_must_be_clock=timestamps_must_be_clock)


def _expand_clock(value: object, stamp: str) -> object:
    if value == "${virtual_clock_rfc3339}":
        return stamp
    if isinstance(value, list):
        return [_expand_clock(item, stamp) for item in value]
    if isinstance(value, dict):
        return {key: _expand_clock(item, stamp) for key, item in value.items()}
    return value


class LiteralReplay:
    """Bounded literal operations over a sealed condition snapshot."""

    def __init__(self, layout: ConditionLayout, clock: VirtualClock, registry: ReplayToolRegistry,
                 entries: tuple[_FileEntry, ...], snapshot_sha256: str) -> None:
        self._layout = layout
        self._clock = clock
        self._registry = registry
        self._entries = entries
        self._by_area = {area: tuple(entry for entry in entries if entry.area == area) for area in _AREAS}
        self._snapshot_sha256 = snapshot_sha256

    @property
    def registry_digest(self) -> ReplayRegistryDigest:
        return self._registry.digest

    def _area(self, area: object) -> str:
        if not isinstance(area, str) or area not in _AREAS or (area == "history" and self._layout.condition != "R1"):
            raise ManifestError("invalid replay area")
        return area

    def _cursor(self, operation: str, area: str, query: str, prefix: str, after: object) -> int:
        expected = {"v": 1, "s": self._snapshot_sha256, "o": operation, "a": area,
                    "q": _sha(query.encode("utf-8")), "p": prefix}
        return 0 if after is None else _cursor_decode(after, expected)

    def _next(self, operation: str, area: str, query: str, prefix: str, n: int) -> str:
        return _cursor_encode({"v": 1, "s": self._snapshot_sha256, "o": operation, "a": area,
                               "q": _sha(query.encode("utf-8")), "p": prefix, "n": n})

    def _verify_entry(self, entry: _FileEntry) -> int:
        fd = _open_regular(self._layout.agent_root, entry.disk_relpath)
        info = os.fstat(fd)
        if (info.st_dev != entry.device or info.st_ino != entry.inode or info.st_size != entry.size
                or info.st_mtime_ns != entry.mtime_ns or not stat.S_ISREG(info.st_mode)):
            os.close(fd)
            raise ManifestError("sealed replay file changed or was replaced")
        return fd

    def list_files(self, area: object, prefix: object = "", after: object = None, limit: object = 100) -> ReplayEnvelope:
        area = self._area(area)
        prefix = _safe_relative(prefix, "prefix", allow_empty=True)
        limit = _integer(limit, "list limit", _MAX_LIST_LIMIT)
        start = self._cursor("list", area, "", prefix, after)
        entries = tuple(entry for entry in self._by_area[area] if not prefix or entry.path.startswith(prefix))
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
        next_value = self._next("list", area, "", prefix, index) if truncated else None
        return ReplayEnvelope(1, tuple(items), truncated, next_value)

    def read_file(self, area: object, path: object, start_byte: object = 0, max_bytes: object = _MAX_READ_BYTES) -> ReplayRead:
        area = self._area(area)
        path = _safe_relative(path, "read")
        if isinstance(start_byte, bool) or not isinstance(start_byte, int) or start_byte < 0:
            raise ManifestError("invalid read start byte")
        max_bytes = _integer(max_bytes, "read byte limit", _MAX_READ_BYTES)
        entry = next((item for item in self._by_area[area] if item.path == path), None)
        if entry is None:
            raise ManifestError("replay file is not allowlisted")
        if start_byte > entry.size:
            raise ManifestError("invalid read start byte")
        fd = self._verify_entry(entry)
        try:
            if start_byte and os.pread(fd, 1, start_byte)[0] & 0xC0 == 0x80:
                raise ManifestError("read start is not a UTF-8 boundary")
            data = os.pread(fd, min(max_bytes + 3, entry.size - start_byte), start_byte)
        finally:
            os.close(fd)
        end = min(len(data), max_bytes)
        while end and _decode_or_none(data[:end]) is None:
            end -= 1
        text = data[:end].decode("utf-8")
        _public_value(text, case_id=self._layout.case_id, condition=self._layout.condition)
        end_byte = start_byte + end
        return ReplayRead(1, entry.evidence_id, entry.path, text, start_byte, end_byte,
                          end_byte == entry.size, None if end_byte == entry.size else end_byte)

    def search_text(self, area: object, query: object, path_prefix: object = "", after: object = None,
                    limit: object = 50) -> ReplayEnvelope:
        area = self._area(area)
        query = _safe_text(query, "search query", _MAX_QUERY)
        prefix = _safe_relative(path_prefix, "path prefix", allow_empty=True)
        limit = _integer(limit, "search limit", _MAX_SEARCH_LIMIT)
        start = self._cursor("search", area, query, prefix, after)
        needle = query.encode("utf-8")
        items: list[dict[str, object]] = []
        ordinal = 0
        next_ordinal: int | None = None
        for entry in self._by_area[area]:
            if prefix and not entry.path.startswith(prefix):
                continue
            fd = self._verify_entry(entry)
            try:
                position = 0
                newline_before = 0
                carry = b""
                while True:
                    chunk = os.read(fd, _SCAN_BLOCK)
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
                                # Evidence IDs and paths were admitted from the sealed
                                # public artifact map.  Only the preview is newly
                                # derived from fixture bytes and therefore needs the
                                # leak screen here.
                                _public_value(preview, case_id=self._layout.case_id, condition=self._layout.condition)
                                items.append(item)
                            ordinal += 1
                        offset = data.find(needle, offset + 1)
                    if next_ordinal is not None:
                        break
                    position += len(chunk)
                    newline_before += chunk.count(b"\n")
                    carry = data[-(len(needle) - 1):] if len(needle) > 1 else b""
            finally:
                os.close(fd)
            if next_ordinal is not None:
                break
        if start > ordinal and next_ordinal is None:
            raise ManifestError("invalid replay cursor")
        truncated = next_ordinal is not None
        next_value = self._next("search", area, query, prefix, next_ordinal) if truncated else None
        return ReplayEnvelope(1, tuple(items), truncated, next_value)

    def current_time(self) -> ReplayTime:
        return ReplayTime(1, _stamp(self._clock.now), self._clock.epoch())

    def invoke(self, tool: object, value: object) -> ReplayInvocation:
        if not isinstance(tool, str):
            raise ManifestError("unknown replay tool")
        self._registry._validate_locked()
        spec = next((item for item in self._registry.specs if item.name == tool), None)
        if spec is None:
            raise ManifestError("unknown replay tool")
        input_value = _canonical_value(value, "replay input")
        encoded = canonical_json_bytes(input_value)
        if len(encoded) > spec.input_limit:
            raise ManifestError("replay input exceeds byte limit")
        _validate_json_schema(input_value, spec.input_schema, "replay input")
        output: object | None = None
        for fixture_input, fixture_output in _fixture_pairs(spec):
            if canonical_json_bytes(fixture_input) == encoded:
                output = _expand_clock(fixture_output, _stamp(self._clock.now))
                break
        if output is None:
            raise ManifestError("replay fixture has no matching input")
        _validate_json_schema(output, spec.output_schema, "replay output")
        if len(canonical_json_bytes(output)) > spec.output_limit:
            raise ManifestError("replay output exceeds byte limit")
        _public_value(output, case_id=self._layout.case_id, condition=self._layout.condition,
                      timestamps_must_be_clock=_stamp(self._clock.now))
        return ReplayInvocation(1, tool, output)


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


def _load_entries(layout: ConditionLayout) -> tuple[_FileEntry, ...]:
    raw = _read_all(layout.root, "agent/artifact-map.json")
    mapping = _strict_json(raw, "artifact map")
    if not isinstance(mapping, dict):
        raise ManifestError("invalid artifact map")
    lock = _strict_json(_read_all(layout.locked_root, "LOCK.json"), "LOCK")
    artifacts = lock.get("artifacts") if isinstance(lock, dict) else None
    if not isinstance(artifacts, list):
        raise ManifestError("invalid locked replay artifacts")
    original = {item.get("artifact_id"): item.get("relpath") for item in artifacts if isinstance(item, dict)}
    entries: list[_FileEntry] = []
    for artifact_id, item in mapping.items():
        if not isinstance(artifact_id, str) or not _IDENTIFIER.fullmatch(artifact_id) or _UUID.fullmatch(artifact_id):
            raise ManifestError("invalid artifact map evidence id")
        if not isinstance(item, dict) or set(item) != {"evidence_id", "path", "size", "sha256", "source_adapter"}:
            raise ManifestError("invalid artifact map entry")
        if item["evidence_id"] != artifact_id or not isinstance(item["path"], str) or not isinstance(item["source_adapter"], str):
            raise ManifestError("invalid artifact map entry")
        disk_relpath = _safe_relative(item["path"], "artifact map")
        if not (disk_relpath.startswith("task/") or disk_relpath.startswith("history/")):
            raise ManifestError("artifact map path is outside agent roots")
        if disk_relpath.startswith("history/") and layout.condition != "R1":
            raise ManifestError("non-R1 layout exposes raw history")
        size = item["size"]
        digest = item["sha256"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0 or not isinstance(digest, str) or not _HASH.fullmatch(digest):
            raise ManifestError("invalid artifact map entry")
        fd = _open_regular(layout.agent_root, disk_relpath)
        try:
            info = os.fstat(fd)
            if info.st_size != size or _sha(_read_fd(fd)) != digest:
                raise ManifestError("artifact map no longer matches sealed bytes")
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                _read_fd(fd).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ManifestError("replay file is not strict UTF-8") from exc
        finally:
            os.close(fd)
        if disk_relpath.startswith("history/"):
            area = "history"
            public = disk_relpath.removeprefix("history/")
        else:
            source_relpath = original.get(artifact_id)
            if not isinstance(source_relpath, str):
                raise ManifestError("artifact map lacks locked source")
            area = "repository" if source_relpath.startswith("repo/") else "task"
            public = disk_relpath.removeprefix("task/")
        entries.append(_FileEntry(area, artifact_id, _safe_relative(public, "public"), disk_relpath,
                                  size, digest, info.st_dev, info.st_ino, info.st_mtime_ns))
    if len({(item.area, item.path) for item in entries}) != len(entries):
        raise ManifestError("duplicate replay file path")
    return tuple(sorted(entries, key=lambda item: (item.area, item.path)))


def _read_all(root: Path, relpath: str) -> bytes:
    fd = _open_regular(root, relpath)
    try:
        return _read_fd(fd)
    finally:
        os.close(fd)


def build_replay_core(layout: ConditionLayout, clock: VirtualClock, registry: ReplayToolRegistry) -> LiteralReplay:
    """Bind a closed file/fixture interface to one externally sealed layout."""
    if type(layout) is not ConditionLayout:
        raise ManifestError("invalid replay layout")
    if not layout.sealed or not verify_layout_hash(layout):
        raise ManifestError("replay layout external seal is invalid")
    _verify_layout_lock_binding(layout)
    if type(clock) is not VirtualClock or _stamp(clock.now) != _stamp(layout.t0) or clock.now != layout.t0:
        raise ManifestError("replay clock does not equal sealed T0")
    if type(registry) is not ReplayToolRegistry:
        raise ManifestError("invalid replay registry")
    registry._validate_locked()
    entries = _load_entries(layout)
    snapshot = _sha(canonical_json_bytes({
        "layout": layout.seal_sha256,
        "entries": [{"area": item.area, "evidence_id": item.evidence_id, "path": item.path,
                     "size": item.size, "sha256": item.sha256, "device": item.device, "inode": item.inode,
                     "mtime_ns": item.mtime_ns} for item in entries],
        "registry": registry.digest.sha256,
        "clock": _stamp(clock.now),
    }))
    return LiteralReplay(layout, clock, registry, entries, snapshot)
