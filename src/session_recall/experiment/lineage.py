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

from .bundle import ConditionLayout, verify_layout_hash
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
    sources: tuple[MaterializedHistorySource, ...]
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
    if _source_identity(r1_sources) != _source_identity(r2_sources):
        raise ManifestError("R1/R2 history source set mismatch")

    digest = hashlib.sha256()
    digest.update(b"corpus-lineage-v1\0")
    records: list[SourceRecord] = []
    record_number = 0
    public_sources: list[MaterializedHistorySource] = []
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
        public_sources.append(left)
        for offset, raw, obj in _jsonl_records(left_bytes, left.source_adapter):
            _validate_record(left.source_adapter, obj, r1_layout.t0)
            if _sha(raw) == r1_layout.prompt_sha256:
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
    fields = ("case_id", "lock_sha256", "manifest_sha256", "prompt_sha256", "t0")
    if any(getattr(r1, field) != getattr(r2, field) for field in fields):
        raise ManifestError("R1/R2 sealed identity mismatch")
    _validate_identity(r1.case_id, r1.t0, r1.lock_sha256, r1.manifest_sha256, r1.prompt_sha256)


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
    for field in ("timestamp", "recorded_at"):
        value = record.get(field)
        if not isinstance(value, str) or not value.endswith("Z"):
            raise ManifestError("history record lacks source-native UTC time")
        if parse_rfc3339(value) >= t0:
            raise ManifestError("history record is not before T0")
    if adapter == "codex-jsonl-v1":
        if record.get("type") not in {"event_msg", "response_item"} or not isinstance(record.get("payload"), dict):
            raise ManifestError("unknown Codex history record variant")
    elif adapter == "claude-jsonl-v1":
        if record.get("type") not in {"user", "assistant", "system", "summary"} or not isinstance(record.get("message"), dict):
            raise ManifestError("unknown Claude history record variant")
    else:
        raise ManifestError("unknown history source adapter")


def _validate_proof(proof: CorpusLineageProof) -> None:
    if not isinstance(proof, CorpusLineageProof) or proof.schema_version != 1:
        raise ManifestError("invalid corpus lineage proof")
    _validate_identity(proof.case_id, proof.t0, proof.lock_sha256, proof.manifest_sha256, proof.prompt_sha256)
    if not _is_hash(proof.corpus_lineage_sha256) or not proof.sources or not proof.records:
        raise ManifestError("invalid corpus lineage proof contents")
    if tuple(source.artifact_id for source in proof.sources) != tuple(sorted(source.artifact_id for source in proof.sources)):
        raise ManifestError("proof sources are not sorted")
    if len({source.artifact_id for source in proof.sources}) != len(proof.sources):
        raise ManifestError("duplicate proof source")
    for source in proof.sources:
        if (_identifier(source.artifact_id, "proof artifact id") != source.evidence_id
                or source.source_adapter not in _ADAPTERS
                or not _is_hash(source.artifact_sha256)
                or "uuid" in source.artifact_id.casefold()):
            raise ManifestError("invalid proof source")
    seen_cursors: set[str] = set()
    for expected, record in enumerate(proof.records, start=1):
        if record.cursor != f"{proof.case_id}-R{expected:06d}" or record.cursor in seen_cursors:
            raise ManifestError("invalid proof cursor")
        seen_cursors.add(record.cursor)
        if record.byte_offset < 0 or record.byte_length <= 0 or not _is_hash(record.record_sha256):
            raise ManifestError("invalid proof record metadata")
    rendered = canonical_json_bytes(proof.canonical()).decode("utf-8")
    if "/" in rendered or "uuid" in rendered.casefold() or _UUID.search(rendered):
        raise ManifestError("proof leaks a private source identifier")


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
