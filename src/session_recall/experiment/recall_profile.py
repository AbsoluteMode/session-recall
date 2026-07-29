"""Sealed, self-contained retrieval profiles used only by replay fixtures.

This module deliberately does not reuse the convenient production ``Store``
constructor for serving: a replay profile is built once, sealed outside the
condition, and is subsequently opened through SQLite's immutable read-only
mode only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import threading
from typing import Any, Callable, Protocol
from urllib.parse import quote
from urllib.parse import urlparse

import sqlite_vec

from ..extract import extract_file, extractor_tag
from ..index import index_corpus
from ..models import Chunk
from ..scope import project_label
from ..store import Store, _COLS, _INT_COLS, sqlite3
from ..transcripts import _codex_role_and_type, _render_claude, _render_codex, codex_file_header
from .bundle import ConditionLayout, _verify_layout_lock_binding, seal_layout, verify_layout_hash
from .lineage import CorpusLineageProof, SourceRecord, VerifiedCorpusLineage, verify_corpus_lineage
from .models import ManifestError, canonical_json_bytes, sha256_path


_HASH = re.compile(r"^[0-9a-f]{64}$")
_SAFE_LABEL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_GIT_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_AUXILIARY_SUFFIXES = ("-wal", "-shm", "-journal")
_BUILD_CAPABILITIES: dict[str, tuple[object, ...]] = {}
_BUILD_CONTEXTS: dict[str, tuple[str, CorpusLineageProof | None, dict[str, dict[str, str]]]] = {}
_PROFILE_SEALS: dict[str, tuple[object, ...]] = {}
_PREFLIGHT_CAPABILITIES: dict[str, tuple[object, str, str | None, str | None, Path | None]] = {}
_PATH_TYPE = type(Path())


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise ManifestError("profile timestamps must be UTC")
    return value.isoformat().replace("+00:00", "Z")


def _canonical_digest(value: object) -> str:
    return _sha(canonical_json_bytes(value))


def _strict_json(data: bytes, name: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{name} has a UTF-8 BOM")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates,
                          parse_float=_no_float, parse_constant=_no_float)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError(f"invalid {name} JSON") from exc


def _hash(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ManifestError(f"invalid {label}")
    return value


def _integer(value: object, label: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ManifestError(f"invalid {label}")
    return value


def _exact_path(value: object, label: str, *, exists: bool = False) -> Path:
    if type(value) is not _PATH_TYPE:
        raise ManifestError(f"invalid {label} path type")
    if exists and (not value.exists() or value.is_symlink()):
        raise ManifestError(f"invalid {label} path")
    return value


def _safe_relpath(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\0" in value:
        raise ManifestError(f"invalid {label}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ManifestError(f"invalid {label}")
    return value


def _served_db_path(profile: "BuiltRecallProfile") -> Path:
    root = _exact_path(profile.service_root, "service root", exists=True)
    _exact_path(profile.db_path, "database")
    expected_name = "oracle.db" if profile.condition == "oracle" else "recall.db"
    canonical = root / expected_name
    if profile.db_path != canonical or not canonical.is_file() or canonical.is_symlink():
        raise ManifestError("profile database is not the fixed service member")
    return canonical


@dataclass(frozen=True)
class EmbeddingFingerprint:
    backend_kind: str
    model_digest: str
    dimension: int
    document_parameters_sha256: str
    query_parameters_sha256: str
    protocol: str

    def __post_init__(self) -> None:
        if not isinstance(self.backend_kind, str) or not _SAFE_LABEL.fullmatch(self.backend_kind):
            raise ManifestError("invalid embedding backend kind")
        _hash(self.model_digest, "embedding model digest")
        _integer(self.dimension, "embedding dimension")
        _hash(self.document_parameters_sha256, "document parameters digest")
        _hash(self.query_parameters_sha256, "query parameters digest")
        if not isinstance(self.protocol, str) or not _SAFE_LABEL.fullmatch(self.protocol):
            raise ManifestError("invalid embedding protocol")

    def canonical(self) -> dict[str, object]:
        return {"backend_kind": self.backend_kind, "model_digest": self.model_digest,
                "dimension": self.dimension,
                "document_parameters_sha256": self.document_parameters_sha256,
                "query_parameters_sha256": self.query_parameters_sha256,
                "protocol": self.protocol}

    @property
    def digest(self) -> str:
        return _canonical_digest(self.canonical())


@dataclass(frozen=True)
class RerankerFingerprint:
    backend_kind: str
    model_digest: str | None
    parameters_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.backend_kind, str) or not _SAFE_LABEL.fullmatch(self.backend_kind):
            raise ManifestError("invalid reranker backend kind")
        if self.model_digest is not None:
            _hash(self.model_digest, "reranker model digest")
        _hash(self.parameters_sha256, "reranker parameters digest")
        if self.backend_kind == "none" and self.model_digest is not None:
            raise ManifestError("none reranker cannot have a model")

    def canonical(self) -> dict[str, object]:
        return {"backend_kind": self.backend_kind, "model_digest": self.model_digest,
                "parameters_sha256": self.parameters_sha256}

    @property
    def digest(self) -> str:
        return _canonical_digest(self.canonical())


NONE_RERANKER = RerankerFingerprint("none", None, _sha(b"reranker:none:v1"))


class EmbeddingBackend(Protocol):
    fingerprint: EmbeddingFingerprint
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


class RerankerBackend(Protocol):
    fingerprint: RerankerFingerprint


@dataclass(frozen=True)
class CorpusRoots:
    claude_projects: Path | None
    codex_dirs: tuple[Path, ...]


Indexer = Callable[["ExperimentBuildStore", EmbeddingBackend, CorpusRoots], int]


@dataclass(frozen=True)
class RecallProfileSettings:
    git_commit: str
    query_limit: int = 20
    service_delay_ms: int = 0
    embedding_preflight: "EmbeddingPreflight | None" = None

    def __post_init__(self) -> None:
        _integer(self.query_limit, "query limit")
        if isinstance(self.service_delay_ms, bool) or not isinstance(self.service_delay_ms, int) or self.service_delay_ms < 0:
            raise ManifestError("invalid service delay")
        if (not isinstance(self.git_commit, str) or not _GIT_COMMIT.fullmatch(self.git_commit)
                or self.git_commit == "0" * 40):
            raise ManifestError("invalid git commit")
        if self.embedding_preflight is not None and type(self.embedding_preflight) is not EmbeddingPreflight:
            raise ManifestError("invalid embedding preflight")


ProfileSettings = RecallProfileSettings


@dataclass(frozen=True)
class EmbeddingPreflight:
    """Offline admission receipt for a Phase-B loopback embedding backend."""
    fingerprint_digest: str
    backend_identity: int
    endpoint: str | None
    cache_sha256: str | None
    capability: str

    def __post_init__(self) -> None:
        _hash(self.fingerprint_digest, "preflight fingerprint digest")
        _integer(self.backend_identity, "preflight backend identity")
        if self.endpoint is not None:
            parsed = urlparse(self.endpoint)
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
                raise ManifestError("embedding backend is not pinned to loopback")
        if self.cache_sha256 is not None:
            _hash(self.cache_sha256, "preflight cache digest")
        if not isinstance(self.capability, str) or not self.capability:
            raise ManifestError("invalid preflight capability")


def _backend_endpoint(embedder: object) -> str | None:
    endpoint = getattr(embedder, "base_url", None)
    if endpoint is None:
        endpoint = getattr(embedder, "endpoint", None)
    if endpoint is not None and not isinstance(endpoint, str):
        raise ManifestError("backend endpoint is malformed")
    return endpoint


def register_in_process_embedding_backend(embedder: EmbeddingBackend) -> EmbeddingPreflight:
    """Evaluator-only socketless registration for one concrete test object."""
    if type(getattr(embedder, "fingerprint", None)) is not EmbeddingFingerprint:
        raise ManifestError("in-process registration requires a typed backend")
    if _backend_endpoint(embedder) is not None:
        raise ManifestError("in-process backend must not report an endpoint")
    capability = secrets.token_urlsafe(32)
    fingerprint = embedder.fingerprint
    _PREFLIGHT_CAPABILITIES[capability] = (embedder, fingerprint.digest, None, None, None)
    return EmbeddingPreflight(fingerprint.digest, id(embedder), None, None, capability)


def preflight_embedding_backend(embedder: EmbeddingBackend, cache_artifact: Path) -> EmbeddingPreflight:
    """Verify an already-cached digest without contacting the backend.

    The receipt is evaluator configuration; this function never constructs a
    client, opens a socket, follows redirects, or downloads a model.
    """
    if type(getattr(embedder, "fingerprint", None)) is not EmbeddingFingerprint:
        raise ManifestError("preflight requires a typed embedding backend")
    marker = _exact_path(cache_artifact, "embedding cache artifact", exists=True)
    endpoint = _backend_endpoint(embedder)
    if endpoint is None:
        raise ManifestError("non-test embedding preflight requires a backend loopback endpoint")
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ManifestError("embedding backend is not pinned to loopback")
    if not marker.is_file() or marker.is_symlink():
        raise ManifestError("pinned embedding model is not present in the local cache")
    cache_digest = sha256_path(marker)
    if cache_digest != embedder.fingerprint.model_digest:
        raise ManifestError("cached model bytes do not match embedding model digest")
    capability = secrets.token_urlsafe(32)
    _PREFLIGHT_CAPABILITIES[capability] = (embedder, embedder.fingerprint.digest, endpoint, cache_digest, marker)
    return EmbeddingPreflight(embedder.fingerprint.digest, id(embedder), endpoint, cache_digest, capability)


def _require_preflight(embedder: EmbeddingBackend, settings: RecallProfileSettings) -> None:
    receipt = settings.embedding_preflight
    if type(receipt) is not EmbeddingPreflight:
        raise ManifestError("embedding backend lacks evaluator-issued preflight")
    registered = _PREFLIGHT_CAPABILITIES.get(receipt.capability)
    if (registered is None or registered[0] is not embedder
            or receipt.backend_identity != id(embedder)
            or receipt.fingerprint_digest != embedder.fingerprint.digest
            or registered[1] != receipt.fingerprint_digest
            or registered[2] != receipt.endpoint
            or registered[3] != receipt.cache_sha256):
        raise ManifestError("embedding preflight capability is not evaluator-issued")
    cache_path = registered[4]
    if cache_path is not None:
        if (_backend_endpoint(embedder) != receipt.endpoint or not cache_path.is_file()
                or cache_path.is_symlink() or sha256_path(cache_path) != receipt.cache_sha256
                or receipt.cache_sha256 != embedder.fingerprint.model_digest):
            raise ManifestError("embedding preflight receipt changed after registration")
    elif _backend_endpoint(embedder) is not None:
        raise ManifestError("socketless embedding backend endpoint changed after registration")


class ExperimentBuildStore(Store):
    """A write-only experiment store with a fixture-pinned vector width."""

    def __init__(self, db_path: Path, explicit_dim: int, embed_fingerprint: str):
        self.explicit_dim = _integer(explicit_dim, "experiment vector dimension")
        self.embed_fingerprint = _hash(embed_fingerprint, "embedding fingerprint")
        if not Path(db_path).parent.is_dir():
            raise ManifestError("experiment database parent must already exist")
        self.db = sqlite3.connect(str(db_path))
        self.db.enable_load_extension(True)
        sqlite_vec.load(self.db)
        self.db.enable_load_extension(False)
        self._schema()

    def _schema(self) -> None:
        col_defs = ", ".join(
            (f"{c} INTEGER" if c in _INT_COLS else
             "source TEXT NOT NULL DEFAULT 'claude'" if c == "source" else f"{c} TEXT")
            for c in _COLS)
        self.db.execute(f"CREATE TABLE chunks(id INTEGER PRIMARY KEY, {col_defs})")
        self.db.execute("CREATE VIRTUAL TABLE vec_chunks USING vec0("
                        f"chunk_id INTEGER PRIMARY KEY, embedding FLOAT[{self.explicit_dim}])")
        self.db.execute("CREATE VIRTUAL TABLE fts_chunks USING fts5(text, chunk_id UNINDEXED)")
        self.db.execute("CREATE TABLE indexed_files(path TEXT PRIMARY KEY, sig TEXT, "
                        "source TEXT NOT NULL DEFAULT 'claude')")
        self.db.execute("CREATE TABLE experiment_profile_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("INSERT INTO experiment_profile_meta(key, value) VALUES (?, ?)",
                        ("embed_fingerprint", self.embed_fingerprint))
        self.db.execute("CREATE INDEX idx_chunks_source_session ON chunks(source, session_id)")
        self.db.execute("CREATE INDEX idx_chunks_file_path ON chunks(file_path)")
        self.db.execute("CREATE INDEX idx_chunks_ts ON chunks(ts)")
        self.db.execute("CREATE INDEX idx_chunks_source_ts ON chunks(source, ts)")
        self.db.commit()

    def add(self, chunk: Chunk, embedding: list[float] | bytes) -> int:
        if isinstance(embedding, bytes):
            if len(embedding) != self.explicit_dim * 4:
                raise ManifestError("serialized experiment vector has wrong dimension")
            try:
                values = struct.unpack(f"<{self.explicit_dim}f", embedding)
            except struct.error as exc:
                raise ManifestError("serialized experiment vector is malformed") from exc
            if not all(math.isfinite(value) for value in values):
                raise ManifestError("serialized experiment vector is non-finite")
        else:
            if len(embedding) != self.explicit_dim or any(
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                    for value in embedding):
                raise ManifestError("experiment vector is non-finite or has wrong dimension")
        return super().add(chunk, embedding)

    def close(self) -> None:
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.close()


@dataclass(frozen=True)
class ChunkMembership:
    chunk_id: int
    content_sha256: str
    evidence_id: str
    cursor: str
    source_record_sha256: tuple[str, ...]

    def canonical(self) -> dict[str, object]:
        return {"chunk_id": self.chunk_id, "content_sha256": self.content_sha256,
                "evidence_id": self.evidence_id, "cursor": self.cursor,
                "source_record_sha256": list(self.source_record_sha256)}


@dataclass(frozen=True)
class BuiltRecallProfile:
    layout: ConditionLayout
    service_root: Path
    db_path: Path
    condition: str
    case_id: str
    t0: datetime
    corpus_lineage_sha256: str | None
    oracle_corpus_sha256: str | None
    index_sha256: str
    membership_sha256: str
    build_sha256: str
    embedding_fingerprint: EmbeddingFingerprint | None
    reranker_fingerprint: RerankerFingerprint
    vector_dimension: int | None
    settings: RecallProfileSettings
    build_capability: str
    sealed: bool = False
    profile_sha256: str | None = None

    @property
    def metadata(self) -> dict[str, object]:
        return _profile_metadata(self)


@dataclass(frozen=True)
class FrozenRecallProfile(BuiltRecallProfile):
    sealed: bool = True
    profile_sha256: str | None = None


def _profile_metadata(profile: BuiltRecallProfile) -> dict[str, object]:
    db_relpath = _profile_db_relpath(profile)
    return {
        "schema_version": 1, "condition": profile.condition, "case_id": profile.case_id,
        "t0": _stamp(profile.t0), "corpus_lineage_sha256": profile.corpus_lineage_sha256,
        "oracle_corpus_sha256": profile.oracle_corpus_sha256,
        "index_sha256": profile.index_sha256, "membership_sha256": profile.membership_sha256,
        "build_sha256": profile.build_sha256,
        "embedding_fingerprint": (profile.embedding_fingerprint.canonical()
                                  if profile.embedding_fingerprint else None),
        "reranker_fingerprint": profile.reranker_fingerprint.canonical(),
        "vector_dimension": profile.vector_dimension,
        "extractor_signatures": {"claude": extractor_tag("claude"), "codex": extractor_tag("codex")},
        "session_recall_git_commit": profile.settings.git_commit,
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_vec_version": getattr(sqlite_vec, "__version__", "pinned"),
        "query_limit": profile.settings.query_limit,
        "service_delay_ms": profile.settings.service_delay_ms,
        "ingestion_enabled": False,
        "embedding_preflight": (
            {"fingerprint_digest": profile.settings.embedding_preflight.fingerprint_digest,
             "endpoint": profile.settings.embedding_preflight.endpoint,
             "cache_sha256": profile.settings.embedding_preflight.cache_sha256}
            if profile.settings.embedding_preflight else None),
        "db_relpath": db_relpath,
        "sealed": profile.sealed,
    }


def _profile_db_relpath(profile: BuiltRecallProfile) -> str:
    return _served_db_path(profile).name


def production_index_adapter(store: ExperimentBuildStore, embedder: EmbeddingBackend,
                             roots: CorpusRoots) -> int:
    return index_corpus(store, embedder, roots.claude_projects, roots.codex_dirs,
                        embed_fingerprint=embedder.fingerprint.digest, strict=True)


def _source_map(layout: ConditionLayout) -> list[dict[str, str]]:
    path = layout.builder_root / "source-map.json"
    expected = {relpath: digest for relpath, digest, _artifact, _placement in layout.expected_inputs}
    if expected.get("builder/source-map.json") != sha256_path(path):
        raise ManifestError("private source map changed after materialization")
    try:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("BOM")
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates,
                             parse_float=_no_float, parse_constant=_no_float)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError("invalid private source map") from exc
    if not isinstance(payload, dict) or payload.get("case_id") != layout.case_id:
        raise ManifestError("source map layout mismatch")
    entries = payload.get("sources")
    if not isinstance(entries, list):
        raise ManifestError("source map sources are missing")
    out: list[dict[str, str]] = []
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"artifact_id", "evidence_id", "source_adapter", "sha256", "condition_relpath"}:
            raise ManifestError("invalid source map entry")
        if not all(isinstance(item[key], str) for key in item):
            raise ManifestError("invalid source map scalar")
        relpath = item["condition_relpath"]
        if not relpath.startswith("builder/") or ".." in Path(relpath).parts or Path(relpath).is_absolute():
            raise ManifestError("source map path is outside builder root")
        if expected.get(relpath) != item["sha256"]:
            raise ManifestError("source map artifact is not an expected input")
        out.append(item)
    return out


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _no_float(_: str) -> None:
    raise ValueError("floats are not admitted")


def _relative_below(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise ManifestError("profile path escaped service root") from exc


def _copy_service_corpus(layout: ConditionLayout, service_root: Path,
                         sources: list[dict[str, str]], *, oracle: bool) -> tuple[CorpusRoots, dict[str, dict[str, str]]]:
    mapping: dict[str, dict[str, str]] = {}
    claude_root = service_root / "corpus" / "claude-projects"
    codex_root = service_root / "corpus" / "codex-sessions"
    oracle_root = service_root / "corpus" / "oracle-exact"
    for entry in sources:
        source = layout.root / entry["condition_relpath"]
        source_bytes = _read_snapshot_file(source)
        if _sha(source_bytes) != entry["sha256"]:
            raise ManifestError("service source is not an admitted exact artifact")
        if oracle:
            target = oracle_root / entry["artifact_id"] / "evidence.jsonl"
        elif entry["source_adapter"] == "claude-jsonl-v1":
            target = claude_root / ("-replay-" + layout.case_id) / (entry["artifact_id"] + ".jsonl")
        elif entry["source_adapter"] == "codex-jsonl-v1":
            target = codex_root / entry["artifact_id"] / "session.jsonl"
        else:
            raise ManifestError("R2 source adapter is not indexable")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source_bytes)
        if _sha(_read_snapshot_file(target)) != entry["sha256"]:
            raise ManifestError("service corpus copy changed")
        _relative_below(service_root, target)
        mapping[str(target)] = entry
    if oracle:
        return CorpusRoots(None, ()), mapping
    return CorpusRoots(claude_root if claude_root.exists() else None,
                       (codex_root,) if codex_root.exists() else ()), mapping


def _check_auxiliary(db_path: Path) -> None:
    if any((db_path.parent / (db_path.name + suffix)).exists() for suffix in _AUXILIARY_SUFFIXES):
        raise ManifestError("profile database has auxiliary SQLite files")


def _relative_service_path(service_root: Path, path: str | Path) -> str:
    candidate = Path(path)
    try:
        return candidate.resolve().relative_to(service_root.resolve()).as_posix()
    except ValueError as exc:
        raise ManifestError("database path escaped service root") from exc


def _persist_relative_paths(db_path: Path, service_root: Path) -> None:
    """Remove mount-specific paths before the sealed DB is hashed."""
    db = sqlite3.connect(str(db_path))
    try:
        paths = [row[0] for row in db.execute("SELECT path FROM indexed_files ORDER BY path")]
        replacements = {path: _relative_service_path(service_root, path) for path in paths}
        if len(set(replacements.values())) != len(replacements):
            raise ManifestError("service corpus paths collide after canonicalization")
        for old, new in replacements.items():
            db.execute("UPDATE chunks SET file_path = ? WHERE file_path = ?", (new, old))
            db.execute("UPDATE indexed_files SET path = ? WHERE path = ?", (new, old))
        db.commit()
        # The original absolute paths otherwise remain in free SQLite pages and
        # make byte hashes mount-dependent even though no live row references
        # them. VACUUM rewrites a compact canonical main database.
        db.execute("VACUUM")
    finally:
        db.close()


def _persist_oracle_relative_paths(db_path: Path, service_root: Path) -> None:
    db = sqlite3.connect(str(db_path))
    try:
        rows = [row[0] for row in db.execute("SELECT path FROM exact_sources ORDER BY path")]
        for path in rows:
            db.execute("UPDATE exact_sources SET path = ? WHERE path = ?",
                       (_relative_service_path(service_root, path), path))
        db.commit()
        db.execute("VACUUM")
    finally:
        db.close()


def _inventory(root: Path) -> dict[str, dict[str, object]]:
    if not root.is_dir() or root.is_symlink():
        raise ManifestError("profile root is unsafe")
    result: dict[str, dict[str, object]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        rel = "." if path == root else path.relative_to(root).as_posix()
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            raise ManifestError("profile contains a symlink")
        if stat.S_ISDIR(info.st_mode):
            result[rel] = {"type": "directory", "mode": mode}
        elif stat.S_ISREG(info.st_mode):
            result[rel] = {"type": "file", "mode": mode, "sha256": sha256_path(path)}
        else:
            raise ManifestError("profile contains an unsafe node")
    return result


def _lineage_records(lineage: VerifiedCorpusLineage) -> tuple[CorpusLineageProof, dict[str, list[SourceRecord]]]:
    verified = verify_corpus_lineage(lineage.proof, lineage.proof_sha256)
    if verified.corpus_lineage_sha256 != lineage.corpus_lineage_sha256:
        raise ManifestError("verified lineage has an inconsistent digest")
    grouped: dict[str, list[SourceRecord]] = {}
    for record in verified.proof.records:
        grouped.setdefault(record.artifact_id, []).append(record)
    return verified.proof, grouped


def _verify_service_lineage(proof: CorpusLineageProof, mapping: dict[str, dict[str, str]],
                            service_root: Path | None = None) -> None:
    """Recompute the Task 3.5 digest from the final copied corpus bytes."""
    by_artifact = {entry["artifact_id"]: (path, entry) for path, entry in mapping.items()}
    if set(by_artifact) != {source.artifact_id for source in proof.sources}:
        raise ManifestError("service corpus source set does not match lineage")
    records_by_artifact: dict[str, list[SourceRecord]] = {}
    for record in proof.records:
        records_by_artifact.setdefault(record.artifact_id, []).append(record)
    digest = hashlib.sha256()
    digest.update(b"corpus-lineage-v1\0")
    for source in proof.sources:
        path, entry = by_artifact[source.artifact_id]
        if (entry["evidence_id"] != source.evidence_id or entry["source_adapter"] != source.source_adapter
                or entry["sha256"] != source.artifact_sha256):
            raise ManifestError("service source declaration differs from lineage")
        candidate = (service_root / _safe_relpath(path, "service corpus path")
                     if service_root is not None else Path(path))
        raw = _read_snapshot_file(candidate)
        if len(raw) != source.byte_size or _sha(raw) != source.artifact_sha256:
            raise ManifestError("service corpus bytes differ from lineage")
        header = canonical_json_bytes({"artifact_id": source.artifact_id,
                                       "source_adapter": source.source_adapter,
                                       "artifact_sha256": source.artifact_sha256})
        digest.update(len(header).to_bytes(8, "big"))
        digest.update(header)
        source_records = records_by_artifact.get(source.artifact_id, [])
        if len(source_records) != source.record_count:
            raise ManifestError("service record count differs from lineage")
        for record in source_records:
            segment = raw[record.byte_offset:record.byte_offset + record.byte_length]
            if len(segment) != record.byte_length or _sha(segment) != record.record_sha256:
                raise ManifestError("service record bytes differ from lineage")
            digest.update(len(segment).to_bytes(8, "big"))
            digest.update(segment)
    if digest.hexdigest() != proof.corpus_lineage_sha256:
        raise ManifestError("service corpus lineage digest mismatch")


def _read_snapshot_file(path: Path) -> bytes:
    """Read a regular service member through an O_NOFOLLOW descriptor.

    Profile construction must verify and consume the same inode, never reopen a
    pathname after a hash check.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ManifestError("service corpus member is unsafe")
            blocks: list[bytes] = []
            while block := os.read(fd, 1024 * 1024):
                blocks.append(block)
            return b"".join(blocks)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ManifestError("service corpus member changed") from exc


def _sealed_native_events(raw: bytes, source: str, t0: datetime) -> list[dict[str, object]]:
    """Classify every exact lineage record without reopening its path.

    Non-turn envelopes are retained as sealed, non-navigable lineage members.
    Only records with actual normalized content receive private native identity
    and public content binding.
    """
    if not raw.endswith(b"\n"):
        raise ManifestError("service corpus JSONL is incomplete")
    output: list[dict[str, object]] = []
    sid = "session"
    offset = 0
    for turn_index, line in enumerate(raw.splitlines(keepends=True)):
        try:
            value = _strict_json(line[:-1], "service lineage record")
        except ManifestError:
            raise
        if not isinstance(value, dict):
            raise ManifestError("service lineage record is not an object")
        stamp = value.get("timestamp")
        if not isinstance(stamp, str):
            raise ManifestError("service lineage record lacks timestamp")
        try:
            occurred = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ManifestError("service lineage record has invalid timestamp") from exc
        if occurred.tzinfo is None or occurred.utcoffset() != UTC.utcoffset(occurred) or occurred >= t0:
            raise ManifestError("service lineage record is post-T0")
        if source == "codex":
            payload = value.get("payload") if isinstance(value.get("payload"), dict) else {}
            if value.get("type") == "session_meta" and isinstance(payload.get("id"), str) and payload["id"]:
                sid = payload["id"]
            role, _kind = _codex_role_and_type(value)
            content = _render_codex(value)
            uuid = f"codex:{sid}:{offset}"
        else:
            message = value.get("message") if isinstance(value.get("message"), dict) else {}
            role = message.get("role") if isinstance(message.get("role"), str) else str(value.get("type") or "")
            content = _render_claude(value)
            sid = str(value.get("sessionId") or sid)
            uuid = str(value.get("uuid") or f"claude:{sid}:{offset}")
        if role in {"user", "assistant", "tool"} and isinstance(content, str) and content:
            output.append({"navigable": True, "source": source, "session_id": sid, "uuid": uuid,
                           "role": role, "content": content, "content_sha256": _sha(content.encode("utf-8")),
                           "occurred_at": _stamp(occurred), "turn_index": turn_index})
        else:
            output.append({"navigable": False})
        offset += len(line)
    return output


def _membership(db_path: Path, mapping: dict[str, dict[str, str]],
                proof: CorpusLineageProof | None,
                records: dict[str, list[SourceRecord]] | None,
                *, oracle: bool, expected_fingerprint: str | None = None) -> tuple[list[ChunkMembership], bytes]:
    db = sqlite3.connect(str(db_path))
    try:
        if not oracle:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            db.enable_load_extension(False)
        chunks = db.execute(f"SELECT id, {', '.join(_COLS)} FROM chunks ORDER BY id").fetchall()
        indexed = db.execute("SELECT path, sig, source FROM indexed_files ORDER BY path").fetchall()
        chunk_ids = {row[0] for row in chunks}
        if not oracle:
            vec_ids = {row[0] for row in db.execute("SELECT chunk_id FROM vec_chunks")}
            fts_ids = {row[0] for row in db.execute("SELECT chunk_id FROM fts_chunks")}
            if chunk_ids != vec_ids or chunk_ids != fts_ids:
                raise ManifestError("profile has orphan or missing vec/FTS rows")
        if {row[0] for row in indexed} != set(mapping):
            raise ManifestError("indexed files are not exactly the admitted service corpus")
        for path, sig, source in indexed:
            entry = mapping[path]
            expected_source = "claude" if entry["source_adapter"] == "claude-jsonl-v1" else "codex"
            if source != expected_source or not isinstance(sig, str) or not sig.startswith(
                    f"{extractor_tag(expected_source)}:"):
                raise ManifestError("indexed source or extractor signature mismatch")
            actual_fingerprint = _profile_fingerprint_from_db(db)
            if (not sig.split(":", 2)[1] == actual_fingerprint
                    or actual_fingerprint != expected_fingerprint):
                raise ManifestError("indexed embedding fingerprint mismatch")
        entries: list[ChunkMembership] = []
        extracted: dict[str, list[Chunk]] = {}
        native_cursors: dict[tuple[str, str, str], str] = {}
        for row in chunks:
            chunk_id, *values = row
            data = dict(zip(_COLS, values, strict=True))
            content_hash = data["content_hash"]
            file_path = data["file_path"]
            offset = data["byte_offset"]
            length = data["byte_len"]
            _safe_relpath(file_path, "stored transcript path")
            physical_path = db_path.parent / file_path
            _relative_below(db_path.parent, physical_path)
            entry = mapping.get(file_path)
            if entry is None:
                raise ManifestError("chunk came from an unadmitted file")
            expected_source = "claude" if entry["source_adapter"] == "claude-jsonl-v1" else "codex"
            if data["source"] != expected_source or _sha(data["text"].encode("utf-8")) != content_hash:
                raise ManifestError("chunk source or content hash mismatch")
            if file_path not in extracted:
                if expected_source == "codex":
                    project = project_label(codex_file_header(physical_path).cwd) or "codex"
                else:
                    project = physical_path.parent.name.lstrip("-").split("-")[-1]
                extracted[file_path] = extract_file(str(physical_path), project=project, source=expected_source)
            identity = tuple(data[column] for column in _COLS)
            def canonical_candidate(candidate: Chunk) -> tuple[object, ...]:
                values = []
                for column in _COLS:
                    value = getattr(candidate, column)
                    values.append(file_path if column == "file_path" else value)
                return tuple(values)
            if sum(canonical_candidate(candidate) == identity for candidate in extracted[file_path]) != 1:
                raise ManifestError("chunk does not exactly match final extractor output")
            if proof is None or records is None:
                raise ManifestError("oracle uses no vector chunks")
            candidates = [record for record in records.get(entry["artifact_id"], [])
                          if record.byte_offset <= offset and offset + length <= record.byte_offset + record.byte_length]
            if len(candidates) != 1:
                raise ManifestError("chunk byte range has ambiguous or absent lineage coverage")
            record = candidates[0]
            if record.evidence_id != entry["evidence_id"] or record.source_adapter != entry["source_adapter"]:
                raise ManifestError("chunk lineage identity mismatch")
            native = (expected_source, data["session_id"], data["uuid"])
            previous = native_cursors.setdefault(native, record.cursor)
            if previous != record.cursor:
                raise ManifestError("native transcript identity maps to multiple public cursors")
            entries.append(ChunkMembership(chunk_id, _hash(content_hash, "chunk content hash"),
                                           entry["evidence_id"], record.cursor,
                                           (record.record_sha256,)))
        payload = {"schema_version": 1, "chunks": [entry.canonical() for entry in entries]}
        return entries, canonical_json_bytes(payload)
    finally:
        db.close()


def _profile_fingerprint_from_db(db: Any) -> str:
    """The build store persists the opaque fingerprint in a metadata table."""
    row = db.execute("SELECT value FROM experiment_profile_meta WHERE key = 'embed_fingerprint'").fetchone()
    if row is None:
        raise ManifestError("experiment fingerprint metadata is missing")
    return _hash(row[0], "stored experiment fingerprint")


def _verify_physical_vectors(db_path: Path, dimension: int) -> None:
    db = sqlite3.connect(str(db_path))
    try:
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        db.enable_load_extension(False)
        row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_chunks'").fetchone()
        found = re.search(r"FLOAT\[(\d+)\]", row[0] if row else "")
        if not found or int(found.group(1)) != dimension:
            raise ManifestError("physical vector schema dimension mismatch")
        for (blob,) in db.execute("SELECT embedding FROM vec_chunks ORDER BY chunk_id"):
            if not isinstance(blob, bytes) or len(blob) != dimension * 4:
                raise ManifestError("physical vector blob has wrong dimension")
            values = struct.unpack(f"<{dimension}f", blob)
            if not all(math.isfinite(value) for value in values):
                raise ManifestError("physical vector blob is non-finite")
    finally:
        db.close()


def _build_snapshot(profile: BuiltRecallProfile) -> tuple[object, ...]:
    _validate_profile_shape(profile)
    return (str(profile.service_root), _profile_db_relpath(profile), profile.case_id, profile.condition,
            _stamp(profile.t0), profile.index_sha256,
            profile.membership_sha256, profile.build_sha256, profile.corpus_lineage_sha256,
            profile.oracle_corpus_sha256, profile.vector_dimension,
            profile.embedding_fingerprint.canonical() if profile.embedding_fingerprint else None,
            profile.reranker_fingerprint.canonical(), profile.settings.query_limit,
            profile.settings.service_delay_ms, profile.settings.git_commit,
            (profile.settings.embedding_preflight.capability if profile.settings.embedding_preflight else None),
            profile.sealed)


def _validate_profile_shape(profile: BuiltRecallProfile) -> None:
    if (type(profile.layout) is not ConditionLayout or type(profile.settings) is not RecallProfileSettings
            or type(profile.t0) is not datetime or type(profile.condition) is not str
            or profile.condition not in {"R2", "oracle"} or type(profile.case_id) is not str):
        raise ManifestError("malformed recall profile")
    _stamp(profile.t0)
    for value, label in ((profile.index_sha256, "profile index hash"),
                         (profile.membership_sha256, "membership hash"),
                         (profile.build_sha256, "build hash")):
        _hash(value, label)
    if profile.condition == "R2":
        if type(profile.embedding_fingerprint) is not EmbeddingFingerprint or type(profile.reranker_fingerprint) is not RerankerFingerprint:
            raise ManifestError("malformed R2 backend fingerprints")
        _integer(profile.vector_dimension, "profile vector dimension")
    elif (profile.embedding_fingerprint is not None or profile.vector_dimension is not None
          or type(profile.reranker_fingerprint) is not RerankerFingerprint):
        raise ManifestError("malformed oracle profile")


def build_frozen_profile(layout: ConditionLayout, settings: RecallProfileSettings,
                         embedder_or_none: EmbeddingBackend | None,
                         reranker_or_none: RerankerBackend | None,
                         verified_lineage_or_none: VerifiedCorpusLineage | None,
                         *, indexer: Indexer = production_index_adapter) -> BuiltRecallProfile:
    if type(layout) is not ConditionLayout or type(settings) is not RecallProfileSettings:
        raise ManifestError("profile build received malformed public dataclasses")
    if layout.condition not in {"R2", "oracle"} or layout.sealed or layout.service_root.exists():
        raise ManifestError("profile requires a fresh unsealed R2 or oracle layout")
    try:
        _verify_layout_lock_binding(layout)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ManifestError("profile build layout is malformed") from exc
    oracle = layout.condition == "oracle"
    if oracle:
        if verified_lineage_or_none is not None or embedder_or_none is not None or reranker_or_none is not None:
            raise ManifestError("oracle is exact-only and accepts no vector backends")
        reranker = NONE_RERANKER
        fingerprint: EmbeddingFingerprint | None = None
        proof = None
        records = None
    else:
        if (embedder_or_none is None or reranker_or_none is None or type(verified_lineage_or_none) is not VerifiedCorpusLineage):
            raise ManifestError("R2 requires lineage, embedding, and reranker backends")
        fingerprint = getattr(embedder_or_none, "fingerprint", None)
        if type(fingerprint) is not EmbeddingFingerprint:
            raise ManifestError("R2 embedder lacks a typed fingerprint")
        _require_preflight(embedder_or_none, settings)
        reranker = getattr(reranker_or_none, "fingerprint", None)
        if type(reranker) is not RerankerFingerprint:
            raise ManifestError("R2 reranker lacks a typed fingerprint")
        proof, records = _lineage_records(verified_lineage_or_none)
        if (proof.case_id != layout.case_id or proof.t0 != layout.t0 or
                proof.lock_sha256 != layout.lock_sha256 or proof.manifest_sha256 != layout.manifest_sha256 or
                proof.prompt_sha256 != layout.prompt_sha256):
            raise ManifestError("lineage does not match R2 layout")
    sources = _source_map(layout)
    try:
        layout.service_root.mkdir(parents=True)
        roots, mapping = _copy_service_corpus(layout, layout.service_root, sources, oracle=oracle)
        if oracle:
            corpus_digest = _canonical_digest([
                {"artifact_id": entry["artifact_id"], "evidence_id": entry["evidence_id"],
                 "source_adapter": entry["source_adapter"], "sha256": _sha(Path(path).read_bytes())}
                for path, entry in sorted(mapping.items(), key=lambda item: item[1]["artifact_id"])
            ])
            db_path = layout.service_root / "oracle.db"
            db = sqlite3.connect(str(db_path))
            try:
                db.execute("CREATE TABLE exact_sources(path TEXT PRIMARY KEY, evidence_id TEXT NOT NULL, sha256 TEXT NOT NULL)")
                for path, entry in sorted(mapping.items()):
                    db.execute("INSERT INTO exact_sources VALUES (?, ?, ?)", (path, entry["evidence_id"], entry["sha256"]))
                db.commit()
            finally:
                db.close()
            _persist_oracle_relative_paths(db_path, layout.service_root)
            membership_bytes = canonical_json_bytes({"schema_version": 1, "chunks": []})
            (layout.service_root / "MEMBERSHIP.json").write_bytes(membership_bytes)
            index_digest = sha256_path(db_path)
            corpus_lineage = None
            oracle_corpus = corpus_digest
            vector_dimension = None
        else:
            assert fingerprint is not None and proof is not None and records is not None and embedder_or_none is not None
            _verify_service_lineage(proof, mapping)
            db_path = layout.service_root / "recall.db"
            store = ExperimentBuildStore(db_path, fingerprint.dimension, fingerprint.digest)
            try:
                indexer(store, embedder_or_none, roots)
            finally:
                store.close()
            _check_auxiliary(db_path)
            _persist_relative_paths(db_path, layout.service_root)
            relative_mapping = {_relative_service_path(layout.service_root, path): entry
                                for path, entry in mapping.items()}
            _verify_physical_vectors(db_path, fingerprint.dimension)
            _entries, membership_bytes = _membership(db_path, relative_mapping, proof, records,
                                                      oracle=False, expected_fingerprint=fingerprint.digest)
            (layout.service_root / "MEMBERSHIP.json").write_bytes(membership_bytes)
            # Membership describes indexed chunks only.  Preserve the complete
            # Task3.5 proof record set as a separately sealed service member so
            # replay wrappers can account for raw-only transcript records too.
            native_lineage: list[dict[str, object]] = []
            by_artifact_native: dict[str, dict[int, dict[str, object]]] = {}
            for artifact_id, records_for_artifact in records.items():
                path = next((layout.service_root / relpath for relpath, item in relative_mapping.items()
                             if item["artifact_id"] == artifact_id), None)
                entry = next((item for item in relative_mapping.values() if item["artifact_id"] == artifact_id), None)
                if path is None or entry is None:
                    raise ManifestError("complete lineage service source is absent")
                source = "claude" if entry["source_adapter"] == "claude-jsonl-v1" else "codex"
                raw = _read_snapshot_file(path)
                observed = _sealed_native_events(raw, source, layout.t0)
                offsets: dict[int, dict[str, object]] = {}
                position = 0
                for line, item in zip(raw.splitlines(keepends=True), observed, strict=True):
                    offsets[position] = item
                    position += len(line)
                if {record.byte_offset for record in records_for_artifact} != set(offsets):
                    raise ManifestError("complete lineage service record offsets changed")
                by_artifact_native[artifact_id] = offsets
            for record in proof.records:
                native = by_artifact_native.get(record.artifact_id, {}).get(record.byte_offset)
                if native is None:
                    raise ManifestError("complete lineage native record is absent")
                native_lineage.append({**record.canonical(), "native": native})
            (layout.service_root / "LINEAGE.json").write_bytes(canonical_json_bytes({
                "schema_version": 1,
                "corpus_lineage_sha256": proof.corpus_lineage_sha256,
                "records": native_lineage,
            }))
            corpus_lineage = proof.corpus_lineage_sha256
            oracle_corpus = None
            index_digest = sha256_path(db_path)
            vector_dimension = fingerprint.dimension
        _check_auxiliary(db_path)
        db = sqlite3.connect(str(db_path))
        try:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ManifestError("profile database quick_check failed")
        finally:
            db.close()
        membership_digest = sha256_path(layout.service_root / "MEMBERSHIP.json")
        build_digest = _canonical_digest({"index_sha256": index_digest, "membership_sha256": membership_digest,
                                          "corpus_lineage_sha256": corpus_lineage, "oracle_corpus_sha256": oracle_corpus})
        cap = secrets.token_urlsafe(32)
        profile = BuiltRecallProfile(layout, layout.service_root, db_path, layout.condition, layout.case_id,
                                     layout.t0, corpus_lineage, oracle_corpus, index_digest, membership_digest,
                                     build_digest, fingerprint, reranker, vector_dimension, settings, cap)
        _BUILD_CAPABILITIES[cap] = _build_snapshot(profile)
        _BUILD_CONTEXTS[cap] = (_canonical_digest(_inventory(layout.service_root)), proof,
                                 ({_relative_service_path(layout.service_root, path): entry
                                   for path, entry in mapping.items()} if not oracle else mapping))
        return profile
    except BaseException:
        if layout.service_root.exists():
            shutil.rmtree(layout.service_root, ignore_errors=True)
        raise


def _make_readonly(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_symlink():
            raise ManifestError("profile contains a symlink")
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


def _fsync_tree(root: Path) -> None:
    """Persist every sealed member and its containing directory before sealing."""
    for path in sorted((item for item in root.rglob("*") if item.is_file()),
                       key=lambda item: item.as_posix()):
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    for path in sorted((root, *(item for item in root.rglob("*") if item.is_dir())),
                       key=lambda item: item.as_posix(), reverse=True):
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def verify_profile_hash(profile: FrozenRecallProfile) -> bool:
    if type(profile) is not FrozenRecallProfile or not profile.sealed or not isinstance(profile.profile_sha256, str):
        return False
    try:
        snapshot = _build_snapshot(profile)
    except (ManifestError, ValueError, TypeError):
        return False
    if _PROFILE_SEALS.get(profile.profile_sha256) != snapshot:
        return False
    try:
        control = profile.service_root / "PROFILE.json"
        if not control.is_file() or control.is_symlink():
            return False
        raw = control.read_bytes()
        if _strict_json(raw, "PROFILE") != profile.metadata:
            return False
        if sha256_path(profile.db_path) != profile.index_sha256:
            return False
        if sha256_path(profile.service_root / "MEMBERSHIP.json") != profile.membership_sha256:
            return False
        _check_auxiliary(profile.db_path)
        return _canonical_digest(_inventory(profile.service_root)) == profile.profile_sha256
    except (OSError, ManifestError):
        return False


def seal_profile(profile: BuiltRecallProfile) -> tuple[FrozenRecallProfile, ConditionLayout]:
    if (type(profile) is not BuiltRecallProfile or profile.sealed or
            _BUILD_CAPABILITIES.get(profile.build_capability) != _build_snapshot(profile)):
        raise ManifestError("profile is not a fresh verified build")
    context = _BUILD_CONTEXTS.get(profile.build_capability)
    if context is None or context[0] != _canonical_digest(_inventory(profile.service_root)):
        raise ManifestError("service corpus changed after the verified build")
    if not profile.service_root.is_dir() or (profile.service_root / "PROFILE.json").exists():
        raise ManifestError("profile service root is incomplete or already sealed")
    _check_auxiliary(profile.db_path)
    membership = profile.service_root / "MEMBERSHIP.json"
    if not membership.is_file() or sha256_path(membership) != profile.membership_sha256 or sha256_path(profile.db_path) != profile.index_sha256:
        raise ManifestError("profile inputs changed before sealing")
    _inventory_digest, proof, mapping = context
    if profile.condition == "R2":
        if proof is None:
            raise ManifestError("R2 profile lost its verified lineage")
        _verify_service_lineage(proof, mapping, profile.service_root)
        _verify_physical_vectors(profile.db_path, profile.vector_dimension or 0)
        _entries, membership_bytes = _membership(profile.db_path, mapping, proof,
                                                  {record.artifact_id: [item for item in proof.records if item.artifact_id == record.artifact_id]
                                                   for record in proof.records}, oracle=False,
                                                  expected_fingerprint=profile.embedding_fingerprint.digest if profile.embedding_fingerprint else None)
        if membership.read_bytes() != membership_bytes:
            raise ManifestError("profile membership no longer verifies")
    else:
        oracle_digest = _canonical_digest([
            {"artifact_id": entry["artifact_id"], "evidence_id": entry["evidence_id"],
             "source_adapter": entry["source_adapter"], "sha256": _sha(Path(path).read_bytes())}
            for path, entry in sorted(mapping.items(), key=lambda item: item[1]["artifact_id"])
        ])
        if oracle_digest != profile.oracle_corpus_sha256:
            raise ManifestError("oracle corpus no longer verifies")
    control = profile.service_root / "PROFILE.json"
    control.write_bytes(canonical_json_bytes({**profile.metadata, "sealed": True}))
    with control.open("rb") as handle:
        os.fsync(handle.fileno())
    _fsync_tree(profile.service_root)
    _make_readonly(profile.service_root)
    _fsync_tree(profile.service_root)
    digest = _canonical_digest(_inventory(profile.service_root))
    sealed_layout = seal_layout(profile.layout, digest)
    frozen = FrozenRecallProfile(**{**profile.__dict__, "layout": sealed_layout,
                                    "sealed": True, "profile_sha256": digest})
    _PROFILE_SEALS[digest] = _build_snapshot(frozen)
    if not verify_profile_hash(frozen) or not verify_layout_hash(sealed_layout):
        raise ManifestError("profile or layout seal did not verify")
    return frozen, sealed_layout


class _QueryCursor:
    def __init__(self, cursor: Any, service_root: Path):
        self._cursor = cursor
        self._service_root = service_root
        self.description = cursor.description

    def _row(self, row: Any) -> Any:
        if row is None or self.description is None:
            return row
        values = list(row)
        for index, column in enumerate(self.description):
            if column[0] in {"path", "file_path"} and isinstance(values[index], str):
                values[index] = str(self._service_root / _safe_relpath(values[index], "stored query path"))
        return tuple(values)

    def fetchone(self) -> Any:
        return self._row(self._cursor.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._row(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield self._row(row)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _QueryConnection:
    def __init__(self, connection: Any, service_root: Path, assert_owner: Callable[[], None] | None = None):
        self._connection = connection
        self._service_root = service_root
        self._assert_owner = assert_owner

    def _parameter(self, value: object) -> object:
        if isinstance(value, str):
            root = str(self._service_root) + os.sep
            if value.startswith(root):
                return _safe_relpath(value[len(root):], "query parameter path")
        return value

    def execute(self, sql: str, parameters: tuple[object, ...] | list[object] = ()) -> _QueryCursor:
        if self._assert_owner is not None:
            self._assert_owner()
        return _QueryCursor(self._connection.execute(sql, tuple(self._parameter(value) for value in parameters)),
                            self._service_root)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class ExperimentQueryStore:
    """Read-only profile DB handle. It intentionally has no Store API for writes."""

    def __init__(self, profile: FrozenRecallProfile, query_embedder: EmbeddingBackend | None,
                 *, cross_thread_read_only: bool = False):
        # The service profile is deliberately independent from the builder tree.
        # Layout verification was required at sealing time; requiring it here
        # would make a correctly frozen service unusable after the private
        # builder root is retired or relocated.
        if not verify_profile_hash(profile):
            raise ManifestError("sealed profile verification failed")
        if profile.vector_dimension is None:
            if query_embedder is not None:
                raise ManifestError("oracle profile does not accept a query embedder")
        else:
            fingerprint = getattr(query_embedder, "fingerprint", None)
            if type(fingerprint) is not EmbeddingFingerprint:
                raise ManifestError("query embedder lacks a typed fingerprint")
            if fingerprint.digest != profile.embedding_fingerprint.digest:
                raise ManifestError("query embedding fingerprint mismatch")
            if fingerprint.dimension != profile.vector_dimension:
                raise ManifestError("query vector dimension mismatch")
        db_path = _served_db_path(profile)
        _check_auxiliary(db_path)
        uri = "file:" + quote(str(db_path), safe="/") + "?mode=ro&immutable=1"
        # Replay preflight builds the exact read-only store before a listener
        # exists, then hands it to its one Uvicorn owner thread.  SQLite's
        # default thread affinity would otherwise force a second, post-bind
        # open.  ``check_same_thread=False`` is safe here only because the
        # replay wrapper performs a one-way exclusive handoff before serving.
        self._cross_thread_read_only = cross_thread_read_only
        self._owner_thread: int | None = threading.get_ident()
        self._conn = sqlite3.connect(uri, uri=True, check_same_thread=not cross_thread_read_only)
        self._conn.enable_load_extension(True)
        sqlite_vec.load(self._conn)
        self._conn.enable_load_extension(False)
        self._conn.execute("PRAGMA query_only=ON")
        if self._conn.execute("PRAGMA query_only").fetchone()[0] != 1:
            self._conn.close()
            raise ManifestError("query-only pragma was not accepted")
        self.db = _QueryConnection(self._conn, profile.service_root, self._assert_owner)
        self.profile = profile
        self._assert_dimension()

    def handoff_to_current_thread(self) -> None:
        """Transfer an explicitly cross-thread read-only store once.

        The preflight/controller thread must not use the store after this
        point; every DB operation is confined to the Uvicorn owner thread.
        """
        if not self._cross_thread_read_only or self._owner_thread is None:
            raise ManifestError("query store cannot be handed off")
        self._owner_thread = threading.get_ident()

    def release_replay_owner(self) -> None:
        if not self._cross_thread_read_only or self._owner_thread != threading.get_ident():
            raise ManifestError("query store owner release is invalid")
        self._owner_thread = None

    def _assert_owner(self) -> None:
        if self._cross_thread_read_only and self._owner_thread != threading.get_ident():
            raise ManifestError("query store used outside its replay owner thread")

    def _assert_dimension(self) -> None:
        if self.profile.vector_dimension is None:
            return
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_chunks'").fetchone()
        found = re.search(r"FLOAT\[(\d+)\]", row[0] if row else "")
        if not found or int(found.group(1)) != self.profile.vector_dimension:
            self._conn.close()
            raise ManifestError("profile physical vector dimension mismatch")

    # The replay service is intentionally compatible with the read surface used
    # by Recall, but none of Store's construction/schema/write methods are
    # inherited or exposed here.
    _filters = staticmethod(Store._filters)
    fts = Store.fts
    get_chunk = Store.get_chunk
    indexed_source = Store.indexed_source
    recent_sessions = Store.recent_sessions
    first_user_text = Store.first_user_text
    stored_sig = Store.stored_sig
    is_indexed = Store.is_indexed

    def knn(self, query_vec: list[float], n: int, scope_root: str | None = None,
            source: str | None = None, start_ts: int | None = None,
            end_ts: int | None = None) -> list[tuple[int, float]]:
        self._assert_owner()
        if self.profile.vector_dimension is None:
            return []
        if (not isinstance(query_vec, list) or len(query_vec) != self.profile.vector_dimension
                or any(isinstance(value, bool) or not isinstance(value, (int, float))
                       or not math.isfinite(value) for value in query_vec)):
            raise ManifestError("query vector is non-finite or has wrong dimension")
        return Store.knn(self, query_vec, n, scope_root, source, start_ts, end_ts)

    def commit(self) -> None:
        raise RuntimeError("experiment query stores never commit")

    def close(self) -> None:
        if self._cross_thread_read_only and self._owner_thread is not None:
            self._assert_owner()
        self._conn.close()


def open_query_only_profile(profile: FrozenRecallProfile,
                            query_embedder_or_none: EmbeddingBackend | None,
                            *, cross_thread_read_only: bool = False) -> ExperimentQueryStore:
    if type(profile) is not FrozenRecallProfile:
        raise ManifestError("a writable profile cannot be served")
    return ExperimentQueryStore(profile, query_embedder_or_none,
                                cross_thread_read_only=cross_thread_read_only)
