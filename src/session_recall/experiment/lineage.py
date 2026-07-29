"""Path-independent, externally sealed lineage proofs for replay history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from .bundle import ConditionLayout, _verify_layout_lock_binding, verify_layout_hash
from .models import ManifestError, canonical_json_bytes
from .provenance import parse_rfc3339


_ADAPTERS = frozenset({"claude-jsonl-v1", "codex-jsonl-v1"})
_HASH = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b")


@dataclass(frozen=True)
class MaterializedHistorySource:
    artifact_id: str
    evidence_id: str
    source_adapter: str
    artifact_sha256: str
    condition_relpath: str


@dataclass(frozen=True)
class LineageSource:
    artifact_id: str
    evidence_id: str
    source_adapter: str
    artifact_sha256: str
    byte_size: int
    record_count: int


@dataclass(frozen=True)
class SourceRecord:
    cursor: str
    artifact_id: str
    evidence_id: str
    source_adapter: str
    byte_offset: int
    byte_length: int
    record_sha256: str

    def canonical(self) -> dict[str, object]:
        return {
            "cursor": self.cursor,
            "artifact_id": self.artifact_id,
            "evidence_id": self.evidence_id,
            "source_adapter": self.source_adapter,
            "byte_offset": self.byte_offset,
            "byte_length": self.byte_length,
            "record_sha256": self.record_sha256,
        }


@dataclass(frozen=True)
class CorpusLineageProof:
    schema_version: int
    case_id: str
    t0: datetime
    prompt_sha256: str
    lock_sha256: str
    manifest_sha256: str
    sources: tuple[LineageSource, ...]
    records: tuple[SourceRecord, ...]
    corpus_lineage_sha256: str

    def canonical(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "case_id": self.case_id,
            "t0": _stamp(self.t0),
            "prompt_sha256": self.prompt_sha256,
            "lock_sha256": self.lock_sha256,
            "manifest_sha256": self.manifest_sha256,
            "sources": [
                {
                    "artifact_id": source.artifact_id,
                    "evidence_id": source.evidence_id,
                    "source_adapter": source.source_adapter,
                    "artifact_sha256": source.artifact_sha256,
                    "byte_size": source.byte_size,
                    "record_count": source.record_count,
                }
                for source in self.sources
            ],
            "records": [record.canonical() for record in self.records],
            "corpus_lineage_sha256": self.corpus_lineage_sha256,
        }


@dataclass(frozen=True)
class VerifiedCorpusLineage:
    proof: CorpusLineageProof
    proof_sha256: str
    corpus_lineage_sha256: str


def build_corpus_lineage(
    r1_layout: ConditionLayout,
    r2_layout: ConditionLayout,
) -> tuple[CorpusLineageProof, str]:
    """Prove identical, physically admitted R1/R2 JSONL source records."""
    _validate_layout_pair(r1_layout, r2_layout)
    r1_sources = _load_sources(r1_layout)
    r2_sources = _load_sources(r2_layout)
    _audit_history_tree(r1_layout, r1_sources)
    _audit_history_tree(r2_layout, r2_sources)
    if _source_identity(r1_sources) != _source_identity(r2_sources):
        raise ManifestError("R1/R2 history source set mismatch")

    digest = hashlib.sha256()
    digest.update(b"corpus-lineage-v1\0")
    records: list[SourceRecord] = []
    record_number = 0
    public_sources: list[LineageSource] = []
    for left, right in zip(r1_sources, r2_sources, strict=True):
        left_bytes = _read_layout_source(r1_layout, left)
        right_bytes = _read_layout_source(r2_layout, right)
        if left_bytes != right_bytes:
            raise ManifestError(f"R1/R2 history bytes mismatch for {left.artifact_id}")
        if _sha(left_bytes) != left.artifact_sha256:
            raise ManifestError(f"history artifact hash mismatch for {left.artifact_id}")
        header = canonical_json_bytes({
            "artifact_id": left.artifact_id,
            "source_adapter": left.source_adapter,
            "artifact_sha256": left.artifact_sha256,
        })
        _append(digest, header)
        parsed = _jsonl_records(left_bytes, left.source_adapter)
        public_sources.append(LineageSource(
            left.artifact_id, left.evidence_id, left.source_adapter,
            left.artifact_sha256, len(left_bytes), len(parsed),
        ))
        for offset, raw, obj in parsed:
            _validate_record(left.source_adapter, obj, r1_layout.t0)
            if _sha(raw[:-1]) in r1_layout.prompt_source_record_sha256:
                raise ManifestError("history includes target prompt bytes")
            _append(digest, raw)
            record_number += 1
            records.append(SourceRecord(
                cursor=f"{r1_layout.case_id}-R{record_number:06d}",
                artifact_id=left.artifact_id,
                evidence_id=left.evidence_id,
                source_adapter=left.source_adapter,
                byte_offset=offset,
                byte_length=len(raw),
                record_sha256=_sha(raw),
            ))
    if not records:
        raise ManifestError("history lineage has no records")
    proof = CorpusLineageProof(
        schema_version=1,
        case_id=r1_layout.case_id,
        t0=r1_layout.t0,
        prompt_sha256=r1_layout.prompt_sha256,
        lock_sha256=r1_layout.lock_sha256,
        manifest_sha256=r1_layout.manifest_sha256,
        sources=tuple(public_sources),
        records=tuple(records),
        corpus_lineage_sha256=digest.hexdigest(),
    )
    _validate_proof(proof)
    return proof, _sha(canonical_json_bytes(proof.canonical()))


def verify_corpus_lineage(
    proof: CorpusLineageProof,
    expected_proof_sha256: str,
) -> VerifiedCorpusLineage:
    """Validate public proof shape, binding it to an evaluator-held digest."""
    _validate_proof(proof)
    if not _is_hash(expected_proof_sha256):
        raise ManifestError("invalid external lineage digest")
    actual = _sha(canonical_json_bytes(proof.canonical()))
    if actual != expected_proof_sha256:
        raise ManifestError("corpus lineage external digest mismatch")
    return VerifiedCorpusLineage(proof, actual, proof.corpus_lineage_sha256)


def _validate_layout_pair(r1: ConditionLayout, r2: ConditionLayout) -> None:
    if r1.condition != "R1" or not r1.sealed or not verify_layout_hash(r1):
        raise ManifestError("R1 layout must be externally sealed")
    if r2.condition != "R2" or r2.sealed:
        raise ManifestError("R2 layout must be unsealed")
    fields = ("case_id", "lock_sha256", "manifest_sha256", "prompt_sha256", "prompt_source_record_sha256", "t0")
    if any(getattr(r1, field) != getattr(r2, field) for field in fields):
        raise ManifestError("R1/R2 sealed identity mismatch")
    _validate_identity(r1.case_id, r1.t0, r1.lock_sha256, r1.manifest_sha256, r1.prompt_sha256)
    _verify_layout_lock_binding(r1)
    _verify_layout_lock_binding(r2)


def _load_sources(layout: ConditionLayout) -> tuple[MaterializedHistorySource, ...]:
    raw = _read_regular(layout.builder_root, "source-map.json")
    rendered = raw.decode("utf-8", errors="replace")
    if "uuid" in rendered.casefold() or _UUID.search(rendered):
        raise ManifestError("source map leaks a private identifier")
    payload = _strict_json(raw, "source map")
    _object(payload, {"schema_version", "case_id", "t0", "prompt_sha256", "sources"}, "source map")
    if (payload["schema_version"] != 1 or payload["case_id"] != layout.case_id
            or payload["t0"] != _stamp(layout.t0) or payload["prompt_sha256"] != layout.prompt_sha256):
        raise ManifestError("source map sealed identity mismatch")
    if not isinstance(payload["sources"], list):
        raise ManifestError("source map sources must be an array")
    sources: list[MaterializedHistorySource] = []
    for item in payload["sources"]:
        _object(item, {"artifact_id", "evidence_id", "source_adapter", "sha256", "condition_relpath"}, "source map entry")
        artifact_id = _identifier(item["artifact_id"], "source artifact id")
        evidence_id = _identifier(item["evidence_id"], "source evidence id")
        if artifact_id != evidence_id:
            raise ManifestError("source map evidence id must equal artifact id")
        adapter = item["source_adapter"]
        if adapter not in _ADAPTERS:
            raise ManifestError("source map contains non-history adapter")
        relpath = _relative(item["condition_relpath"], "source map path")
        required_prefix = "agent/history/" if layout.condition == "R1" else "builder/history/"
        if not relpath.startswith(required_prefix):
            raise ManifestError("source map path is outside admitted history root")
        sources.append(MaterializedHistorySource(artifact_id, evidence_id, adapter, _hash(item["sha256"], "source hash"), relpath))
    if not sources:
        raise ManifestError("source map has no history sources")
    if tuple(source.artifact_id for source in sources) != tuple(sorted(source.artifact_id for source in sources)):
        raise ManifestError("source map is not sorted by artifact id")
    if len({source.artifact_id for source in sources}) != len(sources) or len({source.evidence_id for source in sources}) != len(sources):
        raise ManifestError("duplicate source evidence id")
    return tuple(sources)


def _source_identity(sources: tuple[MaterializedHistorySource, ...]) -> tuple[tuple[str, str, str, str], ...]:
    return tuple((source.artifact_id, source.evidence_id, source.source_adapter, source.artifact_sha256) for source in sources)


def _read_layout_source(layout: ConditionLayout, source: MaterializedHistorySource) -> bytes:
    return _read_regular(layout.root, source.condition_relpath)


def _audit_history_tree(layout: ConditionLayout, sources: tuple[MaterializedHistorySource, ...]) -> None:
    lock = _strict_json(_read_regular(layout.locked_root, "LOCK.json"), "LOCK")
    artifacts = lock.get("artifacts") if isinstance(lock, dict) else None
    if not isinstance(artifacts, list):
        raise ManifestError("locked history artifact list is missing")
    expected_ids = {item.get("artifact_id") for item in artifacts if isinstance(item, dict) and item.get("placement") == "history"}
    if expected_ids != {source.artifact_id for source in sources}:
        raise ManifestError("source map does not equal locked history artifacts")
    prefix = "agent/history" if layout.condition == "R1" else "builder/history"
    expected_paths = {source.condition_relpath for source in sources}
    expected_inputs = {(path, digest, artifact_id, placement) for path, digest, artifact_id, placement in layout.expected_inputs if placement == "history"}
    if expected_inputs != {(source.condition_relpath, source.artifact_sha256, source.artifact_id, "history") for source in sources}:
        raise ManifestError("layout expected history inputs are incomplete")
    if _regular_tree_paths(layout.root, prefix) != expected_paths:
        raise ManifestError("history tree has unproven bytes")
    for source in sources:
        if _sha(_read_layout_source(layout, source)) != source.artifact_sha256:
            raise ManifestError("history tree artifact hash mismatch")


def _regular_tree_paths(root: Path, relpath: str) -> set[str]:
    components = _relative(relpath, "history root").split("/")
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ManifestError("history tree is missing") from exc
    found: set[str] = set()
    try:
        for component in components:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        def visit(fd: int, prefix: str) -> None:
            for name in os.listdir(fd):
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise ManifestError("history tree has unsafe node")
                if stat.S_ISDIR(mode):
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        visit(child, f"{prefix}/{name}")
                    finally:
                        os.close(child)
                else:
                    found.add(f"{prefix}/{name}")
        visit(current, relpath)
        return found
    except OSError as exc:
        raise ManifestError("history tree changed during audit") from exc
    finally:
        os.close(current)


def _jsonl_records(data: bytes, adapter: str) -> tuple[tuple[int, bytes, dict[str, Any]], ...]:
    if not data or not data.endswith(b"\n") or b"\r" in data:
        raise ManifestError("history must be complete LF JSONL")
    records: list[tuple[int, bytes, dict[str, Any]]] = []
    offset = 0
    for line in data.splitlines(keepends=True):
        if line == b"\n":
            raise ManifestError("history has blank JSONL record")
        value = _strict_json(line[:-1], "history record")
        if not isinstance(value, dict):
            raise ManifestError("history record must be an object")
        records.append((offset, line, value))
        offset += len(line)
    return tuple(records)


def _validate_record(adapter: str, record: dict[str, Any], t0: datetime) -> None:
    for field in (("timestamp", "recorded_at") if "recorded_at" in record else ("timestamp",)):
        value = record.get(field)
        if not isinstance(value, str) or not value.endswith("Z"):
            raise ManifestError("history record lacks source-native UTC time")
        if parse_rfc3339(value) >= t0:
            raise ManifestError("history record is not before T0")
    if adapter == "codex-jsonl-v1":
        envelope = record.get("type")
        payload = record.get("payload")
        if envelope not in {"session_meta", "turn_context", "event_msg", "response_item"} or not isinstance(payload, dict):
            raise ManifestError("unknown Codex history record variant")
        kind = payload.get("type")
        if envelope == "event_msg" and kind not in {"user_message", "agent_message", "agent_reasoning", "task_started", "task_complete", "token_count", "exec_command_begin", "exec_command_end", "patch_apply_begin", "patch_apply_end", "mcp_tool_call_begin", "mcp_tool_call_end", "error"}:
            raise ManifestError("unknown Codex event payload variant")
        if envelope == "response_item" and kind not in {"message", "reasoning", "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output", "web_search_call", "tool_search_call", "tool_search_output"}:
            raise ManifestError("unknown Codex response payload variant")
        if envelope == "event_msg" and kind in {"user_message", "agent_message", "error"} and not isinstance(payload.get("message"), str):
            raise ManifestError("invalid Codex event message")
        if envelope == "event_msg" and kind == "agent_reasoning" and not isinstance(payload.get("text", payload.get("message")), str):
            raise ManifestError("invalid Codex reasoning event")
        if envelope == "event_msg" and kind == "task_started" and not isinstance(payload.get("turn_id"), str):
            raise ManifestError("invalid Codex task-start event")
        if envelope == "session_meta" and not _nonempty_string(payload.get("id")):
            raise ManifestError("invalid Codex session metadata")
        if envelope == "turn_context" and not _nonempty_string(payload.get("turn_id")):
            raise ManifestError("invalid Codex turn context")
        if envelope == "event_msg" and kind == "token_count":
            info = payload.get("info")
            totals = info.get("total_token_usage") if isinstance(info, dict) else None
            if not isinstance(totals, dict) or not _nonnegative_int(totals.get("total_tokens")):
                raise ManifestError("invalid Codex token count")
        if envelope == "response_item" and kind == "message":
            if payload.get("role") not in {"user", "assistant"}:
                raise ManifestError("invalid Codex response message")
            _validate_codex_content(payload.get("content"))
        if envelope == "response_item" and kind == "function_call":
            if (not _nonempty_string(payload.get("name")) or not _nonempty_string(payload.get("call_id"))
                    or not isinstance(payload.get("arguments"), str)):
                raise ManifestError("invalid Codex function call")
    elif adapter == "claude-jsonl-v1":
        if record.get("type") not in {"user", "assistant"}:
            raise ManifestError("unknown Claude history record variant")
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != record["type"]:
            raise ManifestError("unknown Claude message variant")
        _validate_claude_content(record["type"], message.get("content"))
    else:
        raise ManifestError("unknown history source adapter")


def _validate_proof(proof: CorpusLineageProof) -> None:
    if (not isinstance(proof, CorpusLineageProof) or not isinstance(proof.schema_version, int)
            or isinstance(proof.schema_version, bool) or proof.schema_version != 1):
        raise ManifestError("invalid corpus lineage proof")
    _validate_identity(proof.case_id, proof.t0, proof.lock_sha256, proof.manifest_sha256, proof.prompt_sha256)
    if (not _is_hash(proof.corpus_lineage_sha256) or not isinstance(proof.sources, tuple)
            or not isinstance(proof.records, tuple) or not proof.sources or not proof.records):
        raise ManifestError("invalid corpus lineage proof contents")
    if not all(isinstance(source, LineageSource) for source in proof.sources):
        raise ManifestError("invalid proof source")
    seen_source_hashes: set[str] = set()
    for source in proof.sources:
        artifact_id = _identifier(source.artifact_id, "proof artifact id")
        if (not isinstance(source.evidence_id, str) or source.evidence_id != artifact_id
                or not isinstance(source.source_adapter, str) or source.source_adapter not in _ADAPTERS or not _is_hash(source.artifact_sha256)
                or not isinstance(source.byte_size, int) or isinstance(source.byte_size, bool) or source.byte_size <= 0
                or not isinstance(source.record_count, int) or isinstance(source.record_count, bool) or source.record_count <= 0
                or source.artifact_sha256 in seen_source_hashes):
            raise ManifestError("invalid proof source")
        seen_source_hashes.add(source.artifact_sha256)
    if tuple(source.artifact_id for source in proof.sources) != tuple(sorted(source.artifact_id for source in proof.sources)):
        raise ManifestError("proof sources are not sorted")
    if len({source.artifact_id for source in proof.sources}) != len(proof.sources):
        raise ManifestError("duplicate proof source")
    source_by_id = {source.artifact_id: source for source in proof.sources}
    source_order = {source.artifact_id: index for index, source in enumerate(proof.sources)}
    offsets = {source.artifact_id: 0 for source in proof.sources}
    counts = {source.artifact_id: 0 for source in proof.sources}
    seen_cursors: set[str] = set()
    seen_locations: set[tuple[str, int]] = set()
    seen_record_hashes: set[str] = set()
    previous_group = 0
    for expected, record in enumerate(proof.records, start=1):
        if (not isinstance(record, SourceRecord) or not isinstance(record.cursor, str)
                or not isinstance(record.artifact_id, str) or not isinstance(record.evidence_id, str)
                or not isinstance(record.source_adapter, str) or not isinstance(record.record_sha256, str)
                or expected > 999999
                or record.cursor != f"{proof.case_id}-R{expected:06d}" or record.cursor in seen_cursors):
            raise ManifestError("invalid proof cursor")
        seen_cursors.add(record.cursor)
        source = source_by_id.get(record.artifact_id)
        if source is not None and source_order[record.artifact_id] < previous_group:
            raise ManifestError("proof record source groups are out of order")
        if source is not None:
            previous_group = source_order[record.artifact_id]
        if (source is None or record.evidence_id != source.evidence_id or record.source_adapter != source.source_adapter
                or not isinstance(record.byte_offset, int) or isinstance(record.byte_offset, bool)
                or not isinstance(record.byte_length, int) or isinstance(record.byte_length, bool)
                or record.byte_offset != offsets[record.artifact_id] or record.byte_length <= 0
                or record.byte_offset + record.byte_length > source.byte_size
                or (record.artifact_id, record.byte_offset) in seen_locations
                or not _is_hash(record.record_sha256) or record.record_sha256 in seen_record_hashes):
            raise ManifestError("invalid proof record metadata")
        seen_locations.add((record.artifact_id, record.byte_offset))
        seen_record_hashes.add(record.record_sha256)
        offsets[record.artifact_id] += record.byte_length
        counts[record.artifact_id] += 1
    if any(offsets[key] != source_by_id[key].byte_size or counts[key] != source_by_id[key].record_count for key in source_by_id):
        raise ManifestError("proof records do not exactly cover declared sources")
    rendered = canonical_json_bytes(proof.canonical()).decode("utf-8")
    if "/" in rendered or "uuid" in rendered.casefold() or _UUID.search(rendered):
        raise ManifestError("proof leaks a private source identifier")


def _validate_codex_content(content: object) -> None:
    if not isinstance(content, list) or not content:
        raise ManifestError("invalid Codex response message")
    for block in content:
        if (not isinstance(block, dict) or block.get("type") not in {"input_text", "output_text"}
                or not isinstance(block.get("text"), str)):
            raise ManifestError("invalid Codex response content block")


def _validate_claude_content(role: str, content: object) -> None:
    if isinstance(content, str):
        if content:
            return
        raise ManifestError("invalid Claude message content")
    if not isinstance(content, list) or not content:
        raise ManifestError("invalid Claude message content")
    for block in content:
        if not isinstance(block, dict):
            raise ManifestError("invalid Claude message content block")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            continue
        if role == "assistant" and kind == "thinking" and isinstance(block.get("thinking"), str):
            continue
        if (role == "assistant" and kind == "tool_use" and _nonempty_string(block.get("id"))
                and _nonempty_string(block.get("name")) and isinstance(block.get("input"), dict)):
            continue
        if role == "user" and kind == "tool_result" and isinstance(block.get("content"), (str, list)):
            continue
        raise ManifestError("invalid Claude message content block")


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_identity(case_id: str, t0: datetime, lock_sha256: str, manifest_sha256: str, prompt_sha256: str) -> None:
    _identifier(case_id, "case id")
    _stamp(t0)
    for value, name in ((lock_sha256, "lock hash"), (manifest_sha256, "manifest hash"), (prompt_sha256, "prompt hash")):
        _hash(value, name)


def _append(digest: hashlib._Hash, value: bytes) -> None:
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def _read_regular(root: Path, relpath: str) -> bytes:
    relpath = _relative(relpath, "layout path")
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = relpath.split("/")
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        final = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        try:
            if not stat.S_ISREG(os.fstat(final).st_mode):
                raise ManifestError("unsafe lineage source")
            chunks: list[bytes] = []
            while block := os.read(final, 1024 * 1024):
                chunks.append(block)
            return b"".join(chunks)
        finally:
            os.close(final)
    except OSError as exc:
        raise ManifestError("unsafe lineage source path") from exc
    finally:
        os.close(current)


def _strict_json(data: bytes, name: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{name} has UTF-8 BOM")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes, parse_float=_no_float, parse_constant=_no_constant)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError(f"invalid {name} JSON") from exc


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _no_float(value: str) -> None:
    raise ValueError("floating JSON values are forbidden")


def _no_constant(value: str) -> None:
    raise ValueError("nonfinite JSON values are forbidden")


def _object(value: Any, fields: set[str], name: str) -> None:
    if not isinstance(value, dict) or set(value) != fields:
        raise ManifestError(f"invalid {name} fields")


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) or _UUID.fullmatch(value):
        raise ManifestError(f"invalid {name}")
    return value


def _relative(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\0" in value or value.endswith("/"):
        raise ManifestError(f"invalid {name}")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ManifestError(f"invalid {name}")
    return value


def _hash(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _is_hash(value):
        raise ManifestError(f"invalid {name}")
    return value


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _stamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise ManifestError("lineage T0 must be aware UTC")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
