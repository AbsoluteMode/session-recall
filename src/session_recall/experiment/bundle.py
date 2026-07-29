"""Deterministic bundle auditing, locking, and condition filesystem layouts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import re
import secrets
import unicodedata
from typing import Any, Mapping

from .attestation import SandboxRunner, TrustedVerifier, VerificationTrace, verify_provenance
from .models import ArtifactSpec, CaseManifest, ManifestError, canonical_json_bytes, sha256_path
from .provenance import validate_artifact_times


_CONDITIONS = frozenset({"R0", "R1", "R2", "oracle"})
_UUID_RE = re.compile(r"(?i)^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
_UUID_ANY_RE = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_LOCK_CAPABILITIES: dict[str, tuple[object, ...]] = {}
_MATERIALIZATION_CAPABILITIES: dict[str, set[tuple[object, ...]]] = {}


@dataclass(frozen=True)
class AuditFinding:
    code: str
    relpath: str
    detail: str = ""


@dataclass(frozen=True)
class AuditReport:
    findings: tuple[AuditFinding, ...]
    traces: tuple[VerificationTrace, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.findings


@dataclass(frozen=True)
class LockedBundle:
    root: Path
    lock_sha256: str
    manifest_sha256: str
    case_id: str
    t0: datetime
    prompt_sha256: str
    prompt_source_record_sha256: tuple[str, ...]
    lock_capability: str
    artifacts: tuple[ArtifactSpec, ...]
    traces: tuple[VerificationTrace, ...]


@dataclass(frozen=True)
class ConditionLayout:
    root: Path
    condition: str
    agent_root: Path
    builder_root: Path
    service_root: Path
    lock_sha256: str
    manifest_sha256: str
    case_id: str
    t0: datetime
    prompt_sha256: str
    prompt_source_record_sha256: tuple[str, ...]
    locked_root: Path
    materialization_capability: str
    sealed: bool
    profile_hash: str | None = None
    seal_sha256: str | None = None
    expected_inputs: tuple[tuple[str, str, str, str], ...] = ()


def audit_bundle(root: Path, manifest: CaseManifest, capture_root: Path, registry: Mapping[str, TrustedVerifier], runner: SandboxRunner) -> AuditReport:
    """Check an untrusted artifact root against its evaluator-side manifest."""
    root = Path(root)
    findings: list[AuditFinding] = []
    traces: list[VerificationTrace] = []
    if not root.is_dir() or root.is_symlink():
        return AuditReport((AuditFinding("invalid_root", "."),))
    if not _safe_identifier(manifest.case_id) or any(not _safe_identifier(item.artifact_id) for item in manifest.artifacts):
        return AuditReport((AuditFinding("invalid_identifier", "."),))
    actual = _scan(root, findings)
    declared = {artifact.relpath: artifact for artifact in manifest.artifacts}
    for relpath in sorted(actual - set(declared)):
        findings.append(AuditFinding("undeclared_file", relpath))
    for relpath, artifact in sorted(declared.items()):
        if relpath not in actual:
            findings.append(AuditFinding("missing_file", relpath))
            if artifact.artifact_id == manifest.prompt_artifact_id:
                findings.append(AuditFinding("missing_prompt", relpath))
            continue
        try:
            data = _read_regular(root, relpath)
        except ManifestError as exc:
            findings.append(AuditFinding("unsafe_file", relpath, str(exc)))
            continue
        if sha256_bytes(data) != artifact.sha256:
            findings.append(AuditFinding("hash_mismatch", relpath))
        for pattern in manifest.forbidden_patterns:
            if pattern.encode("utf-8") in data:
                findings.append(AuditFinding("forbidden_pattern", relpath, pattern))
        try:
            _validate_temporal_class(artifact, manifest)
        except ManifestError as exc:
            findings.append(AuditFinding("invalid_time", relpath, str(exc)))
        if not _placement_compatible(artifact):
            findings.append(AuditFinding("invalid_placement", relpath))
        attestation = next((item for item in manifest.provenance_attestations if item.provenance_id == artifact.provenance_id), None)
        if attestation is None:
            findings.append(AuditFinding("missing_attestation", relpath))
        else:
            try:
                traces.append(verify_provenance(manifest, artifact, attestation, capture_root, registry, runner))
            except ManifestError as exc:
                findings.append(AuditFinding("provenance", relpath, str(exc)))
    findings.sort(key=lambda item: (item.relpath, item.code))
    return AuditReport(tuple(findings), tuple(sorted(traces, key=lambda item: item.attestation_id)))


def lock_bundle(root: Path, manifest: CaseManifest, capture_root: Path, registry: Mapping[str, TrustedVerifier], runner: SandboxRunner, data_root: Path) -> LockedBundle:
    report = audit_bundle(root, manifest, capture_root, registry, runner)
    if not report.ok:
        rendered = ", ".join(f"{item.code}:{item.relpath}" for item in report.findings)
        raise ManifestError(f"bundle audit failed: {rendered}")
    data_root = Path(data_root)
    if data_root.exists() and (not data_root.is_dir() or data_root.is_symlink()):
        raise ValueError("data root must be a real directory")
    data_root.mkdir(parents=True, exist_ok=True)
    target = data_root / manifest.case_id
    if target.exists():
        raise ValueError("locked bundle target must be fresh")
    target.mkdir(mode=0o700)
    try:
        artifact_hashes: dict[str, str] = {}
        source_versions: dict[str, str] = {}
        captures: dict[str, str] = {}
        for artifact in manifest.artifacts:
            destination = target / artifact.relpath
            _copy_verified(root, artifact.relpath, target, artifact.relpath, artifact.sha256)
            artifact_hashes[artifact.artifact_id] = artifact.sha256
            source_versions[artifact.provenance_id] = artifact.source_version_sha256
            attestation = next(item for item in manifest.provenance_attestations if item.provenance_id == artifact.provenance_id)
            captures[attestation.attestation_id] = attestation.capture_record_sha256
        trace_hash = sha256_bytes(canonical_json_bytes([trace.canonical() for trace in report.traces]))
        manifest_sha256 = _manifest_sha(manifest)
        prompt = next(item for item in manifest.artifacts if item.artifact_id == manifest.prompt_artifact_id)
        prompt_source_hashes = _prompt_source_record_hashes(target, prompt)
        lock = {
            "schema_version": 1, "case_id": manifest.case_id, "manifest_sha256": manifest_sha256,
            "t0": _stamp(manifest.t0), "prompt_sha256": prompt.sha256,
            "prompt_source_record_sha256": list(prompt_source_hashes),
            "artifacts": [_lock_artifact(item) for item in manifest.artifacts],
            "artifact_sha256": artifact_hashes, "source_version_sha256": source_versions,
            "capture_record_sha256": captures, "provenance_verification_sha256": trace_hash,
            "locked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        lock_path = target / "LOCK.json"
        lock_path.write_bytes(canonical_json_bytes(lock))
        _make_readonly(target)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    locked = LockedBundle(target, sha256_path(lock_path), manifest_sha256, manifest.case_id, manifest.t0, prompt.sha256, prompt_source_hashes, secrets.token_urlsafe(32), manifest.artifacts, report.traces)
    _LOCK_CAPABILITIES[locked.lock_capability] = _locked_capability_snapshot(locked)
    return locked


def materialize_condition(locked: LockedBundle, condition: str, layout_root: Path) -> ConditionLayout:
    if condition not in _CONDITIONS:
        raise ValueError("unknown replay condition")
    _verify_locked_bundle(locked)
    layout_root = Path(layout_root)
    if layout_root.exists() and (not layout_root.is_dir() or layout_root.is_symlink() or any(layout_root.iterdir())):
        raise ValueError("layout output must be fresh")
    layout_root.mkdir(parents=True, exist_ok=True)
    agent = layout_root / "agent"
    builder = layout_root / "builder"
    agent.mkdir()
    builder.mkdir()
    artifact_map: dict[str, dict[str, object]] = {}
    source_entries: list[dict[str, str]] = []
    expected_inputs: list[tuple[str, str, str, str]] = []
    prompt_id = next(item.artifact_id for item in locked.artifacts if item.source_adapter == "prompt-packet-v1")
    try:
        for artifact in locked.artifacts:
            placement = artifact.placement
            if not _placement_compatible(artifact):
                raise ManifestError(f"invalid artifact placement {placement}")
            if placement == "evaluator":
                continue
            if condition not in artifact.available_in:
                continue
            if artifact.temporal_class == "post_t0_evaluator":
                continue
            destination_id = artifact.artifact_id
            if placement == "history":
                destination_root = agent / "history" if condition == "R1" else builder / "history"
                if condition not in {"R1", "R2"}:
                    continue
            elif placement == "oracle_history":
                if condition != "oracle":
                    continue
                destination_root = builder / "oracle-history"
            else:
                destination_root = agent / "task"
            destination = destination_root / destination_id / Path(artifact.relpath).name
            destination_relpath = destination.relative_to(layout_root).as_posix()
            _copy_verified(locked.root, artifact.relpath, layout_root, destination_relpath, artifact.sha256)
            expected_inputs.append((destination_relpath, artifact.sha256, artifact.artifact_id, artifact.placement))
            if placement == "task" and artifact.artifact_id != prompt_id:
                area = "repository" if artifact.kind == "repository" else "task"
                artifact_map[artifact.artifact_id] = {
                    "evidence_id": artifact.artifact_id,
                    "path": destination.relative_to(agent).as_posix(),
                    "size": destination.stat().st_size,
                    "sha256": artifact.sha256,
                    "source_adapter": artifact.source_adapter,
                    "area": area,
                }
            if placement in {"history", "oracle_history"}:
                source_entries.append({
                    "artifact_id": artifact.artifact_id,
                    "evidence_id": artifact.artifact_id,
                    "source_adapter": artifact.source_adapter,
                    "sha256": artifact.sha256,
                    "condition_relpath": destination_relpath,
                })
                if condition == "R1":
                    artifact_map[artifact.artifact_id] = {
                        "evidence_id": artifact.artifact_id,
                        "path": destination.relative_to(agent).as_posix(),
                        "size": destination.stat().st_size,
                        "sha256": artifact.sha256,
                        "source_adapter": artifact.source_adapter,
                        "area": "history",
                    }
        source_map = {
            "schema_version": 1,
            "case_id": locked.case_id,
            "t0": _stamp(locked.t0),
            "prompt_sha256": locked.prompt_sha256,
            "sources": sorted(source_entries, key=lambda item: item["artifact_id"]),
        }
        (agent / "artifact-map.json").write_bytes(canonical_json_bytes(artifact_map))
        (builder / "source-map.json").write_bytes(canonical_json_bytes(source_map))
        expected_inputs.append(("agent/artifact-map.json", sha256_path(agent / "artifact-map.json"), "generated-artifact-map", "generated"))
        expected_inputs.append(("builder/source-map.json", sha256_path(builder / "source-map.json"), "generated-source-map", "generated"))
        _make_readonly(agent)
        capability = locked.lock_capability
        layout = ConditionLayout(layout_root, condition, agent, builder, layout_root / "service", locked.lock_sha256, locked.manifest_sha256, locked.case_id, locked.t0, locked.prompt_sha256, locked.prompt_source_record_sha256, locked.root, capability, False, expected_inputs=tuple(expected_inputs))
        _MATERIALIZATION_CAPABILITIES.setdefault(capability, set()).add(_layout_capability_snapshot(layout))
        if condition in {"R0", "R1"}:
            return seal_layout(layout)
        return layout
    except BaseException:
        _make_writable(layout_root)
        shutil.rmtree(layout_root, ignore_errors=True)
        raise


def seal_layout(layout: ConditionLayout, profile_hash: str | None = None) -> ConditionLayout:
    _validate_layout_identity(layout)
    _verify_layout_lock_binding(layout)
    if not layout.expected_inputs:
        raise ManifestError("layout must carry locked projected inputs")
    if layout.sealed:
        return layout
    if layout.condition in {"R2", "oracle"} and (not isinstance(profile_hash, str) or not _is_hash(profile_hash)):
        raise ValueError("sealed profile hash is required")
    if layout.condition in {"R0", "R1"} and profile_hash is not None:
        raise ValueError("R0/R1 do not accept a profile hash")
    layout_path = layout.root / "LAYOUT.json"
    if layout_path.exists():
        raise ValueError("layout already has a seal")
    layout_path.write_bytes(b"")
    _make_readonly(layout.root)
    hashes = _seal_inventory(layout.root, layout.expected_inputs)
    layout_path.chmod(0o644)
    payload = {
        "schema_version": 1, "condition": layout.condition, "lock_sha256": layout.lock_sha256,
        "manifest_sha256": layout.manifest_sha256, "case_id": layout.case_id,
        "t0": _stamp(layout.t0), "prompt_sha256": layout.prompt_sha256,
        "prompt_source_record_sha256": list(layout.prompt_source_record_sha256),
        "profile_hash": profile_hash, "sealed": True, "files": hashes,
    }
    layout_path.write_bytes(canonical_json_bytes(payload))
    layout_path.chmod(0o444)
    seal_sha256 = sha256_path(layout_path)
    return replace(layout, sealed=True, profile_hash=profile_hash, seal_sha256=seal_sha256)


def verify_layout_hash(layout: ConditionLayout) -> bool:
    path = layout.root / "LAYOUT.json"
    if not layout.sealed or not isinstance(layout.seal_sha256, str) or not path.is_file() or path.is_symlink():
        return False
    if sha256_path(path) != layout.seal_sha256:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    try:
        _validate_layout_identity(layout)
    except (ManifestError, ValueError):
        return False
    if not isinstance(payload, dict) or payload.get("sealed") is not True or payload.get("condition") != layout.condition or payload.get("lock_sha256") != layout.lock_sha256 or payload.get("manifest_sha256") != layout.manifest_sha256 or payload.get("case_id") != layout.case_id or payload.get("t0") != _stamp(layout.t0) or payload.get("prompt_sha256") != layout.prompt_sha256 or payload.get("prompt_source_record_sha256") != list(layout.prompt_source_record_sha256):
        return False
    if payload.get("profile_hash") != layout.profile_hash or not isinstance(payload.get("files"), dict):
        return False
    try:
        _verify_layout_lock_binding(layout)
        return payload["files"] == _layout_hashes(layout.root)
    except (OSError, ValueError):
        return False


def _validate_temporal_class(artifact: ArtifactSpec, manifest: CaseManifest) -> None:
    if artifact.temporal_class == "pre_t0":
        validate_artifact_times(artifact, manifest.t0)
    elif artifact.temporal_class == "prompt":
        if artifact.valid_time != manifest.t0 or artifact.recorded_time != manifest.t0:
            raise ManifestError("prompt timestamps must equal T0")
    elif artifact.temporal_class == "post_t0_evaluator":
        if artifact.valid_time <= manifest.t0 or artifact.recorded_time <= manifest.t0 or artifact.available_in != frozenset({"evaluator"}):
            raise ManifestError("invalid evaluator artifact timing")
    else:
        raise ManifestError("unknown temporal class")


def _scan(root: Path, findings: list[AuditFinding], prefix: Path = Path()) -> set[str]:
    files: set[str] = set()
    with os.scandir(root) as entries:
        for entry in entries:
            relative = (prefix / entry.name).as_posix()
            if entry.is_symlink():
                findings.append(AuditFinding("symlink", relative))
            elif entry.is_dir(follow_symlinks=False):
                files |= _scan(Path(entry.path), findings, prefix / entry.name)
            elif entry.is_file(follow_symlinks=False):
                files.add(relative)
            else:
                findings.append(AuditFinding("non_regular_file", relative))
    return files


def _read_regular(root: Path, relpath: str) -> bytes:
    components = Path(relpath).parts
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in components[:-1]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        final = os.open(components[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        try:
            if not stat.S_ISREG(os.fstat(final).st_mode):
                raise ManifestError("not a regular file")
            blocks = []
            while block := os.read(final, 1024 * 1024):
                blocks.append(block)
            return b"".join(blocks)
        finally:
            os.close(final)
    except OSError as exc:
        raise ManifestError("unsafe artifact path") from exc
    finally:
        os.close(current)


def _copy_verified(root: Path, relpath: str, destination_root: Path, destination_relpath: str, expected_sha256: str) -> None:
    """Copy from a no-follow descriptor and verify both ends before use."""
    source_fd = _open_regular(root, relpath)
    try:
        digest = hashlib.sha256()
        destination_fd = _open_destination(destination_root, destination_relpath)
        try:
            while block := os.read(source_fd, 1024 * 1024):
                digest.update(block)
                _write_all(destination_fd, block)
            os.fsync(destination_fd)
            os.lseek(destination_fd, 0, os.SEEK_SET)
            destination_digest = hashlib.sha256()
            while block := os.read(destination_fd, 1024 * 1024):
                destination_digest.update(block)
            if digest.hexdigest() != expected_sha256 or destination_digest.hexdigest() != expected_sha256:
                raise ManifestError("artifact changed during verified copy")
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise ManifestError("short destination write")
        view = view[written:]


def _open_destination(root: Path, relpath: str) -> int:
    if not _safe_relative_path(relpath):
        raise ManifestError("unsafe destination path")
    components = Path(relpath).parts
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in components[:-1]:
            try:
                next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            except FileNotFoundError:
                os.mkdir(component, mode=0o700, dir_fd=current)
                next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        return os.open(components[-1], os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=current)
    except OSError as exc:
        raise ManifestError("unsafe destination path") from exc
    finally:
        os.close(current)


def _open_regular(root: Path, relpath: str) -> int:
    components = Path(relpath).parts
    current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in components[:-1]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        final = os.open(components[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        if not stat.S_ISREG(os.fstat(final).st_mode):
            os.close(final)
            raise ManifestError("not a regular file")
        return final
    except OSError as exc:
        raise ManifestError("unsafe artifact path") from exc
    finally:
        os.close(current)


def _verify_locked_bundle(locked: LockedBundle) -> None:
    if _LOCK_CAPABILITIES.get(locked.lock_capability) != _locked_capability_snapshot(locked):
        raise ManifestError("locked bundle lacks a provenance-issued capability")
    if not _safe_identifier(locked.case_id):
        raise ManifestError("invalid locked bundle identifier")
    if not locked.root.is_dir() or locked.root.is_symlink():
        raise ManifestError("invalid locked bundle root")
    lock_path = locked.root / "LOCK.json"
    if not lock_path.is_file() or lock_path.is_symlink() or sha256_path(lock_path) != locked.lock_sha256:
        raise ManifestError("locked bundle seal mismatch")
    payload = _read_lock_payload(lock_path)
    if (payload.get("schema_version") != 1 or payload.get("case_id") != locked.case_id
            or payload.get("manifest_sha256") != locked.manifest_sha256
            or payload.get("t0") != _stamp(locked.t0)
            or payload.get("prompt_sha256") != locked.prompt_sha256
            or payload.get("prompt_source_record_sha256") != list(locked.prompt_source_record_sha256)):
        raise ManifestError("locked bundle control mismatch")
    declared = payload.get("artifact_sha256")
    if not isinstance(declared, dict):
        raise ManifestError("invalid locked artifact hashes")
    for artifact in locked.artifacts:
        if not _safe_identifier(artifact.artifact_id) or not _safe_relative_path(artifact.relpath) or not _placement_compatible(artifact):
            raise ManifestError("invalid locked artifact invariant")
        if declared.get(artifact.artifact_id) != artifact.sha256:
            raise ManifestError("locked artifact declaration mismatch")
        if sha256_bytes(_read_regular(locked.root, artifact.relpath)) != artifact.sha256:
            raise ManifestError("locked artifact hash mismatch")
    if payload.get("artifacts") != [_lock_artifact(item) for item in locked.artifacts]:
        raise ManifestError("locked artifact control mismatch")


def _verify_layout_lock_binding(layout: ConditionLayout) -> None:
    if (_LOCK_CAPABILITIES.get(layout.materialization_capability) is None
            or _layout_capability_snapshot(layout) not in _MATERIALIZATION_CAPABILITIES.get(layout.materialization_capability, set())):
        raise ManifestError("layout lacks a materialization capability")
    if not layout.locked_root.is_dir() or layout.locked_root.is_symlink():
        raise ManifestError("layout has no genuine locked bundle")
    lock_path = layout.locked_root / "LOCK.json"
    if not lock_path.is_file() or lock_path.is_symlink() or sha256_path(lock_path) != layout.lock_sha256:
        raise ManifestError("layout locked bundle seal mismatch")
    payload = _read_lock_payload(lock_path)
    if (payload.get("case_id") != layout.case_id or payload.get("manifest_sha256") != layout.manifest_sha256
            or payload.get("t0") != _stamp(layout.t0) or payload.get("prompt_sha256") != layout.prompt_sha256
            or payload.get("prompt_source_record_sha256") != list(layout.prompt_source_record_sha256)):
        raise ManifestError("layout locked bundle identity mismatch")
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise ManifestError("layout locked bundle lacks artifacts")
    _validate_lock_artifacts(layout.locked_root, artifacts)


def _read_lock_payload(path: Path) -> dict[str, Any]:
    try:
        value = _strict_json(path.read_bytes(), "LOCK")
    except OSError as exc:
        raise ManifestError("invalid locked bundle control file") from exc
    required = {
        "schema_version", "case_id", "manifest_sha256", "t0", "prompt_sha256",
        "prompt_source_record_sha256", "artifacts", "artifact_sha256",
        "source_version_sha256", "capture_record_sha256",
        "provenance_verification_sha256", "locked_at",
    }
    if not isinstance(value, dict) or set(value) != required or value.get("schema_version") != 1:
        raise ManifestError("invalid locked bundle control file")
    return value


def _lock_artifact(artifact: ArtifactSpec) -> dict[str, object]:
    return {
        "artifact_id": artifact.artifact_id, "relpath": artifact.relpath,
        "sha256": artifact.sha256, "placement": artifact.placement,
        "source_adapter": artifact.source_adapter,
        "available_in": sorted(artifact.available_in),
        "temporal_class": artifact.temporal_class,
    }


def _validate_lock_artifacts(root: Path, artifacts: list[Any]) -> None:
    seen: set[str] = set()
    for item in artifacts:
        required = {"artifact_id", "relpath", "sha256", "placement", "source_adapter", "available_in", "temporal_class"}
        if not isinstance(item, dict) or set(item) != required:
            raise ManifestError("invalid locked artifact declaration")
        artifact_id = item.get("artifact_id")
        if not _safe_identifier(artifact_id) or artifact_id in seen or not _safe_relative_path(item.get("relpath")):
            raise ManifestError("invalid locked artifact declaration")
        seen.add(artifact_id)
        if not _is_hash(item.get("sha256")) or not isinstance(item.get("available_in"), list):
            raise ManifestError("invalid locked artifact declaration")
        if sha256_bytes(_read_regular(root, item["relpath"])) != item["sha256"]:
            raise ManifestError("locked artifact hash mismatch")


def _prompt_source_record_hashes(root: Path, prompt: ArtifactSpec) -> tuple[str, ...]:
    value = _strict_json(_read_regular(root, prompt.relpath), "prompt packet")
    if not isinstance(value, dict) or set(value) != {"schema_version", "turns"} or value.get("schema_version") != 1 or not isinstance(value.get("turns"), list) or not value["turns"]:
        raise ManifestError("prompt must be a canonical prompt packet")
    hashes: list[str] = []
    for turn in value["turns"]:
        if not isinstance(turn, dict) or set(turn) != {"role", "source_record_sha256", "content"} or turn.get("role") != "user" or not isinstance(turn.get("content"), str) or not _is_hash(turn.get("source_record_sha256")):
            raise ManifestError("invalid prompt packet turn")
        hashes.append(turn["source_record_sha256"])
    if len(set(hashes)) != len(hashes):
        raise ManifestError("duplicate prompt source record hash")
    return tuple(hashes)


def _seal_inventory(root: Path, expected_inputs: tuple[tuple[str, str, str, str], ...]) -> dict[str, dict[str, object]]:
    """Build the committed inventory and validate fixed inputs from the same reads."""
    inventory = _layout_hashes(root)
    for relpath, expected_sha256, artifact_id, placement in expected_inputs:
        if not _safe_identifier(artifact_id) or placement not in {"task", "history", "oracle_history", "generated"}:
            raise ManifestError("invalid expected fixed input")
        entry = inventory.get(relpath)
        if not isinstance(entry, dict) or entry.get("type") != "file" or entry.get("sha256") != expected_sha256:
            raise ManifestError("expected fixed input changed before seal")
    return inventory


def _manifest_sha(manifest: CaseManifest) -> str:
    def normalize(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat().replace("+00:00", "Z")
        if isinstance(value, frozenset):
            return sorted(normalize(item) for item in value)
        if isinstance(value, tuple):
            return [normalize(item) for item in value]
        if hasattr(value, "__dataclass_fields__"):
            return normalize(asdict(value))
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        return value
    return sha256_bytes(canonical_json_bytes(normalize(manifest)))


def _layout_hashes(root: Path) -> dict[str, dict[str, object]]:
    inventory: dict[str, dict[str, object]] = {}
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        raise ValueError("layout root is unsafe")
    inventory["."] = {"type": "directory", "mode": stat.S_IMODE(root_info.st_mode)}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("layout contains unsafe filesystem node")
        if stat.S_ISDIR(info.st_mode):
            inventory[relative] = {"type": "directory", "mode": mode}
        elif path.name == "LAYOUT.json":
            inventory[relative] = {"type": "file", "mode": mode}
        else:
            inventory[relative] = {"type": "file", "mode": mode, "sha256": sha256_bytes(_read_regular(root, relative))}
    return inventory


def _make_readonly(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_symlink():
            raise ManifestError("symlink cannot be sealed")
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


def _make_writable(root: Path) -> None:
    for path in sorted(root.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    root.chmod(0o755)


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _safe_identifier(value: str) -> bool:
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) is not None
            and _UUID_ANY_RE.search(value) is None)


def _safe_relative_path(value: str) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\0" in value or re.match(r"^[A-Za-z]:", value):
        return False
    if unicodedata.normalize("NFC", value) != value or value.endswith("/"):
        return False
    return all(part not in {"", ".", ".."} for part in value.split("/"))


def _placement_compatible(artifact: ArtifactSpec) -> bool:
    if artifact.placement == "task":
        return (artifact.temporal_class in {"pre_t0", "prompt"} and artifact.available_in <= _CONDITIONS
                and artifact.source_adapter == ("prompt-packet-v1" if artifact.temporal_class == "prompt" else "opaque-file-v1"))
    if artifact.placement == "history":
        return (artifact.temporal_class == "pre_t0" and artifact.available_in == frozenset({"R1", "R2"})
                and artifact.source_adapter in {"claude-jsonl-v1", "codex-jsonl-v1"})
    if artifact.placement == "oracle_history":
        return (artifact.temporal_class == "pre_t0" and artifact.available_in == frozenset({"oracle"})
                and artifact.source_adapter == "oracle-exact-v1")
    if artifact.placement == "evaluator":
        return (artifact.temporal_class == "post_t0_evaluator" and artifact.available_in == frozenset({"evaluator"})
                and artifact.source_adapter == "evaluator-private-v1")
    return False


def _stamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise ManifestError("sealed T0 must be aware UTC")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _validate_layout_identity(layout: ConditionLayout) -> None:
    if not _safe_identifier(layout.case_id) or not _is_hash(layout.lock_sha256) or not _is_hash(layout.manifest_sha256) or not _is_hash(layout.prompt_sha256):
        raise ManifestError("invalid sealed layout identity")
    if (layout.agent_root != layout.root / "agent" or layout.builder_root != layout.root / "builder"
            or layout.service_root != layout.root / "service"):
        raise ManifestError("layout roots must remain below the layout root")
    _stamp(layout.t0)


def _layout_capability_snapshot(layout: ConditionLayout) -> tuple[object, ...]:
    return (
        layout.root, layout.condition, layout.agent_root, layout.builder_root,
        layout.service_root, layout.lock_sha256, layout.manifest_sha256,
        layout.case_id, layout.t0, layout.prompt_sha256,
        layout.prompt_source_record_sha256, layout.locked_root,
        layout.expected_inputs,
    )


def _locked_capability_snapshot(locked: LockedBundle) -> tuple[object, ...]:
    return (locked.root, locked.lock_sha256, locked.manifest_sha256, locked.case_id,
            locked.t0, locked.prompt_sha256, locked.prompt_source_record_sha256,
            tuple(_lock_artifact(item) for item in locked.artifacts),
            tuple(trace.canonical() for trace in locked.traces))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strict_json(data: bytes, name: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{name} has UTF-8 BOM")
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes,
                          parse_float=_no_float, parse_constant=_no_constant)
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
    raise ValueError(f"float {value} is forbidden")


def _no_constant(value: str) -> None:
    raise ValueError(f"constant {value} is forbidden")
