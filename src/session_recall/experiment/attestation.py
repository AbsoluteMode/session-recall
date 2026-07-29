"""Fail-closed verification of private capture attestations.

Capture records and receipt paths never leave this evaluator-side module.  The
only result exposed to bundle locking is a small canonical verification trace.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import time
from typing import Any, Mapping

from .models import ArtifactSpec, CaseManifest, ManifestError, ProvenanceAttestation, canonical_json_bytes
from .provenance import parse_rfc3339


_HASH = re.compile(r"^[0-9a-f]{64}$")
_MAX_JSON = 1024 * 1024
_MAX_STDOUT = 64 * 1024
_MAX_REQUEST = 64 * 1024
_SANDBOX_POLICY = "(version 1) (deny default) (allow process*) (allow file-read*) (allow file-write*) (deny network*)"
_PLUGIN_ENV = {
    "PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_REPLACE_OBJECTS": "1",
}


@dataclass(frozen=True)
class TrustedVerifier:
    plugin_id: str
    executable: Path
    executable_sha256: str
    policy_id: str
    allowed_signer_ids: frozenset[str]
    trust_material_path: Path
    trust_material_sha256: str
    permitted_time_semantics: frozenset[str]


@dataclass(frozen=True)
class SandboxRunner:
    """Pinned no-network process launcher supplied by the evaluator."""

    executable: Path
    executable_sha256: str
    profile: str


@dataclass(frozen=True)
class VerificationTrace:
    attestation_id: str
    verifier: str
    source_version_sha256: str
    capture_record_sha256: str
    system_time: datetime
    plugin_id: str
    policy_id: str
    ok: bool
    capture_relpath: None = None

    def canonical(self) -> dict[str, object]:
        return {
            "attestation_id": self.attestation_id,
            "verifier": self.verifier,
            "source_version_sha256": self.source_version_sha256,
            "capture_record_sha256": self.capture_record_sha256,
            "system_time": _stamp(self.system_time),
            "plugin_id": self.plugin_id,
            "policy_id": self.policy_id,
            "ok": self.ok,
        }


def verify_provenance(
    manifest: CaseManifest,
    artifact: ArtifactSpec,
    attestation: ProvenanceAttestation,
    capture_root: Path,
    registry: Mapping[str, TrustedVerifier],
    runner: SandboxRunner,
) -> VerificationTrace:
    """Verify an artifact's content and independent pre-T0 trusted time proof.

    Any malformed or incomplete private input raises ``ManifestError``.  There
    is intentionally no success fallback for content-only captures.
    """
    if not isinstance(capture_root, Path) or not capture_root.is_dir() or capture_root.is_symlink():
        raise ManifestError("invalid capture root")
    if not registry:
        raise ManifestError("missing trusted verifier registry")
    if artifact.provenance_id != attestation.provenance_id:
        raise ManifestError("attestation provenance mismatch")
    if artifact.source_version_sha256 != attestation.source_version_sha256:
        raise ManifestError("attestation source version mismatch")
    envelope_bytes = _read_capture(capture_root, attestation.capture_relpath, limit=_MAX_JSON)
    if _sha(envelope_bytes) != attestation.capture_record_sha256:
        raise ManifestError("capture record hash mismatch")
    envelope = _strict_json(envelope_bytes, "capture record")
    _object(envelope, {"schema_version", "kind", "attestation_id", "provenance_id", "case_id", "artifact_id", "source_version_sha256", "system_time", "subject", "time_proof"}, "capture envelope")
    if envelope["schema_version"] != 1 or envelope["kind"] != attestation.verifier:
        raise ManifestError("capture envelope kind mismatch")
    expected = {
        "attestation_id": attestation.attestation_id, "provenance_id": attestation.provenance_id,
        "case_id": manifest.case_id, "artifact_id": artifact.artifact_id,
        "source_version_sha256": artifact.source_version_sha256, "system_time": _stamp(attestation.system_time),
    }
    for name, value in expected.items():
        if envelope[name] != value:
            raise ManifestError(f"capture envelope {name} mismatch")
    system_time = _z_time(envelope["system_time"], "system time")
    if system_time > manifest.t0 or (system_time == manifest.t0 and artifact.artifact_id != manifest.prompt_artifact_id):
        raise ManifestError("capture system time is not eligible")
    subject = envelope["subject"]
    if not isinstance(subject, dict) or not isinstance(envelope["time_proof"], dict):
        raise ManifestError("capture envelope subject/time proof must be objects")
    if attestation.verifier == "jsonl_prefix":
        subject_hash = _verify_jsonl(manifest, artifact, subject, capture_root)
    elif attestation.verifier == "signed_export":
        subject_hash = _verify_signed_export(artifact, subject, capture_root)
    elif attestation.verifier == "git_object":
        subject_hash = _verify_git_object(artifact, subject, capture_root, runner)
    else:  # Manifest parsing currently prevents this, but the boundary is fail-closed.
        raise ManifestError("unknown provenance verifier")
    plugin_id, policy_id = _verify_time_proof(
        envelope["time_proof"], capture_root, registry, runner, manifest, artifact, subject_hash, system_time
    )
    return VerificationTrace(
        attestation.attestation_id, attestation.verifier, artifact.source_version_sha256,
        attestation.capture_record_sha256, system_time, plugin_id, policy_id, True,
    )


def _verify_jsonl(manifest: CaseManifest, artifact: ArtifactSpec, subject: dict[str, Any], root: Path) -> str:
    prompt = artifact.artifact_id == manifest.prompt_artifact_id
    required = {"source_format", "source_relpath", "source_blob_sha256", "prefix_end_offset", "prefix_record_count", "cutoff"}
    required |= {"derived"} if prompt else {"derived_artifact_sha256"}
    _object(subject, required, "jsonl subject")
    source_format = subject["source_format"]
    if source_format not in {"fixture-jsonl-v1", "codex-jsonl-v1", "claude-jsonl-v1"}:
        raise ManifestError("unknown JSONL source format")
    source = _read_capture(root, _path(subject["source_relpath"], "source_relpath"))
    if _sha(source) != _hash(subject["source_blob_sha256"], "source_blob_sha256"):
        raise ManifestError("source blob hash mismatch")
    _jsonl_records(source, "source")
    offset, count = subject["prefix_end_offset"], subject["prefix_record_count"]
    if not isinstance(offset, int) or isinstance(offset, bool) or not (0 < offset <= len(source)):
        raise ManifestError("invalid prefix end offset")
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        raise ManifestError("invalid prefix record count")
    prefix = source[:offset]
    if not prefix.endswith(b"\n") or b"\r" in prefix:
        raise ManifestError("JSONL prefix must end at LF without CRLF")
    records = _jsonl_records(prefix, "prefix")
    for _, record in _jsonl_records(source, "source"):
        _validate_adapter_record(source_format, record)
    if len(records) != count:
        raise ManifestError("prefix record count mismatch")
    for raw, obj in records:
        if _event_time(obj) >= manifest.t0:
            raise ManifestError("JSONL prefix includes record at or after T0")
        if _recorded_time(obj) >= manifest.t0:
            raise ManifestError("JSONL prefix includes record recorded at or after T0")
    remainder = source[offset:]
    next_record = _first_jsonl_record(remainder, "source remainder") if remainder else None
    cutoff = subject["cutoff"]
    if not isinstance(cutoff, dict):
        raise ManifestError("JSONL cutoff must be an object")
    if prompt:
        _object(cutoff, {"kind", "boundary_record_sha256"}, "prompt cutoff")
        if cutoff["kind"] != "first_tool_or_history_action" or next_record is None:
            raise ManifestError("prompt attestation requires a recognized boundary")
        raw_boundary, boundary = next_record
        if _sha(raw_boundary) != _hash(cutoff["boundary_record_sha256"], "boundary record hash"):
            raise ManifestError("prompt boundary hash mismatch")
        if any(_is_boundary(source_format, item) for _, item in records):
            raise ManifestError("prompt prefix omits the first operational boundary")
        if not _is_boundary(source_format, boundary):
            raise ManifestError("prompt attestation boundary is not an operational action")
        derived = subject["derived"]
        _object(derived, {"kind", "selection_policy", "artifact_sha256", "redaction"}, "prompt derived")
        if derived["kind"] != "prompt_packet_v1" or derived["selection_policy"] != "all_user_events_before_boundary":
            raise ManifestError("unsupported prompt packet derivation")
        packet = _prompt_packet(source_format, records, derived["redaction"])
        packet_bytes = canonical_json_bytes(packet)
        expected_hash = _hash(derived["artifact_sha256"], "prompt artifact hash")
        if expected_hash != artifact.sha256 or _sha(packet_bytes) != expected_hash:
            raise ManifestError("prompt packet artifact mismatch")
    else:
        _object(cutoff, {"kind", "t0"}, "JSONL cutoff")
        if cutoff["kind"] != "strict_before_t0" or _z_time(cutoff["t0"], "cutoff T0") != manifest.t0:
            raise ManifestError("invalid JSONL cutoff")
        if next_record is not None and _event_time(next_record[1]) < manifest.t0:
            raise ManifestError("JSONL prefix does not stop at first cutoff failure")
        expected_hash = _hash(subject["derived_artifact_sha256"], "derived artifact hash")
        if expected_hash != artifact.sha256 or _sha(prefix) != expected_hash:
            raise ManifestError("derived JSONL artifact mismatch")
    if _sha(prefix) != artifact.source_version_sha256:
        raise ManifestError("JSONL source version mismatch")
    return _sha(source)


def _verify_signed_export(artifact: ArtifactSpec, subject: dict[str, Any], root: Path) -> str:
    _object(subject, {"export_relpath", "export_sha256", "media_type"}, "signed export subject")
    if not isinstance(subject["media_type"], str) or not subject["media_type"]:
        raise ManifestError("invalid export media type")
    data = _read_capture(root, _path(subject["export_relpath"], "export_relpath"))
    digest = _sha(data)
    if digest != _hash(subject["export_sha256"], "export_sha256") or digest != artifact.source_version_sha256:
        raise ManifestError("signed export source version mismatch")
    if digest != artifact.sha256:
        raise ManifestError("signed export artifact mismatch")
    return digest


def _verify_git_object(artifact: ArtifactSpec, subject: dict[str, Any], root: Path, runner: SandboxRunner) -> str:
    _object(subject, {"bundle_relpath", "bundle_sha256", "object_format", "object_id", "object_type", "object_content_sha256", "require_zero_prerequisites"}, "git subject")
    if subject["object_format"] not in {"sha1", "sha256"} or not isinstance(subject["object_type"], str):
        raise ManifestError("unsupported git object declaration")
    oid_len = 40 if subject["object_format"] == "sha1" else 64
    oid = subject["object_id"]
    if not isinstance(oid, str) or not re.fullmatch(rf"[0-9a-f]{{{oid_len}}}", oid):
        raise ManifestError("invalid full git object id")
    if subject["require_zero_prerequisites"] is not True:
        raise ManifestError("git bundle must require zero prerequisites")
    bundle = _read_capture(root, _path(subject["bundle_relpath"], "bundle_relpath"))
    if _sha(bundle) != _hash(subject["bundle_sha256"], "bundle_sha256"):
        raise ManifestError("git bundle hash mismatch")
    header = bundle.split(b"\n\n", 1)[0]
    if not header.startswith(b"# v") or any(line.startswith(b"-") for line in header.splitlines()):
        raise ManifestError("thin or invalid git bundle")
    with tempfile.TemporaryDirectory(prefix="replay-git-") as temporary:
        repo = Path(temporary) / "repo"
        _git(runner, ["git", "init", "--bare", f"--object-format={subject['object_format']}", str(repo)])
        bundle_path = Path(temporary) / "capture.bundle"
        bundle_path.write_bytes(bundle)
        _git(runner, ["git", "-C", str(repo), "bundle", "verify", str(bundle_path)])
        _git(runner, ["git", "-C", str(repo), "bundle", "unbundle", str(bundle_path)])
        kind = _git(runner, ["git", "-C", str(repo), "cat-file", "-t", oid]).stdout.decode().strip()
        if kind != subject["object_type"]:
            raise ManifestError("git object type mismatch")
        content = _git(runner, ["git", "-C", str(repo), "cat-file", subject["object_type"], oid]).stdout
    canonical = kind.encode() + b" " + str(len(content)).encode() + b"\0" + content
    digest = _sha(canonical)
    if digest != _hash(subject["object_content_sha256"], "object_content_sha256") or digest != artifact.source_version_sha256:
        raise ManifestError("git object source version mismatch")
    if artifact.sha256 != _sha(content):
        raise ManifestError("git artifact mismatch")
    return _sha(bundle)


def _verify_time_proof(proof: dict[str, Any], root: Path, registry: Mapping[str, TrustedVerifier], runner: SandboxRunner, manifest: CaseManifest, artifact: ArtifactSpec, subject_hash: str, system_time: datetime) -> tuple[str, str]:
    _object(proof, {"kind", "plugin_id", "policy_id", "receipt_relpath", "receipt_sha256"}, "trusted time proof")
    if proof["kind"] != "trusted_plugin":
        raise ManifestError("unsupported time proof")
    plugin_id = proof["plugin_id"]
    verifier = registry.get(plugin_id) if isinstance(plugin_id, str) else None
    if verifier is None or verifier.plugin_id != plugin_id:
        raise ManifestError("untrusted verifier plugin")
    if proof["policy_id"] != verifier.policy_id:
        raise ManifestError("trusted verifier policy mismatch")
    _validate_verifier(verifier)
    _validate_runner(runner)
    receipt_relpath = _path(proof["receipt_relpath"], "receipt_relpath")
    receipt_fd, receipt = _open_capture(root, receipt_relpath)
    try:
        receipt_hash = _sha(receipt)
        if receipt_hash != _hash(proof["receipt_sha256"], "receipt_sha256"):
            raise ManifestError("receipt hash mismatch")
        request = canonical_json_bytes({
            "schema_version": 1, "plugin_id": verifier.plugin_id, "policy_id": verifier.policy_id,
            "case_id": manifest.case_id, "artifact_id": artifact.artifact_id, "subject_sha256": subject_hash,
            "receipt_path": f"/dev/fd/{receipt_fd}", "receipt_sha256": receipt_hash,
            "claimed_system_time": _stamp(system_time), "trust_material_path": str(verifier.trust_material_path.resolve()),
        })
        completed = _run_bounded(runner, [str(verifier.executable)], request, receipt_fd)
    finally:
        os.close(receipt_fd)
    if completed.returncode != 0 or len(completed.stdout) > _MAX_STDOUT:
        raise ManifestError("trusted verifier rejected receipt")
    response = _strict_json(completed.stdout, "trusted verifier output")
    _object(response, {"schema_version", "ok", "plugin_id", "policy_id", "subject_sha256", "receipt_sha256", "verified_system_time", "time_semantics", "signer_id"}, "trusted verifier output")
    if response["schema_version"] != 1 or response["ok"] is not True:
        raise ManifestError("trusted verifier did not pass receipt")
    for key, expected in {"plugin_id": verifier.plugin_id, "policy_id": verifier.policy_id, "subject_sha256": subject_hash, "receipt_sha256": receipt_hash}.items():
        if response[key] != expected:
            raise ManifestError(f"trusted verifier {key} mismatch")
    if _z_time(response["verified_system_time"], "verified system time") != system_time:
        raise ManifestError("trusted verifier system time mismatch")
    if response["time_semantics"] not in verifier.permitted_time_semantics:
        raise ManifestError("unpermitted trusted time semantics")
    if response["signer_id"] not in verifier.allowed_signer_ids:
        raise ManifestError("untrusted receipt signer")
    return verifier.plugin_id, verifier.policy_id


def _validate_verifier(verifier: TrustedVerifier) -> None:
    for path, digest, name in ((verifier.executable, verifier.executable_sha256, "verifier executable"), (verifier.trust_material_path, verifier.trust_material_sha256, "trust material")):
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise ManifestError(f"missing {name}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or _sha(Path(path).read_bytes()) != _hash(digest, name + " hash"):
            raise ManifestError(f"invalid {name}")
    if not verifier.allowed_signer_ids or "*" in verifier.allowed_signer_ids:
        raise ManifestError("trusted verifier signer allowlist is unsafe")


def _validate_runner(runner: SandboxRunner) -> None:
    if not isinstance(runner, SandboxRunner):
        raise ManifestError("missing compliant no-network sandbox runner")
    try:
        info = os.lstat(runner.executable)
    except OSError as exc:
        raise ManifestError("missing sandbox runner") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or _sha(Path(runner.executable).read_bytes()) != _hash(runner.executable_sha256, "sandbox runner hash"):
        raise ManifestError("invalid sandbox runner")
    if runner.profile != _SANDBOX_POLICY:
        raise ManifestError("sandbox runner does not deny network")


def _run_bounded(runner: SandboxRunner, argv: list[str], request: bytes, receipt_fd: int | None = None) -> subprocess.CompletedProcess[bytes]:
    """Capture verifier stdout incrementally and kill its process group on excess."""
    command = [str(runner.executable), "-p", runner.profile, *argv]
    if len(request) > _MAX_REQUEST:
        raise ManifestError("trusted verifier request exceeds limit")
    deadline = time.monotonic() + 5
    try:
        kwargs: dict[str, Any] = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL,
                                  "shell": False, "env": _PLUGIN_ENV, "start_new_session": True}
        if receipt_fd is not None:
            kwargs["pass_fds"] = (receipt_fd,)
        process = subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise ManifestError("trusted verifier execution failed") from exc
    assert process.stdin is not None and process.stdout is not None
    try:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        output = bytearray()
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        written = 0
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(process)
                raise ManifestError("trusted verifier timed out")
            events = selector.select(remaining)
            if not events and process.poll() is not None:
                break
            for key, _ in events:
                if key.fileobj is process.stdin:
                    if written == len(request):
                        selector.unregister(process.stdin)
                        process.stdin.close()
                    else:
                        written += os.write(key.fd, request[written:])
                else:
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > _MAX_STDOUT:
                        _kill_process_group(process)
                        raise ManifestError("trusted verifier stdout exceeds limit")
        returncode = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        return subprocess.CompletedProcess(command, returncode, bytes(output), b"")
    except (BrokenPipeError, OSError, subprocess.TimeoutExpired) as exc:
        _kill_process_group(process)
        raise ManifestError("trusted verifier execution failed") from exc
    finally:
        if process.poll() is None:
            _kill_process_group(process)


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def _prompt_packet(source_format: str, records: list[tuple[bytes, dict[str, Any]]], redaction: Any) -> dict[str, object]:
    turns = []
    for raw, record in records:
        text = _user_text(source_format, record)
        if text is not None:
            turns.append({"role": "user", "source_record_sha256": _sha(raw), "content": text})
    if not turns:
        raise ManifestError("prompt packet has no user events")
    if not isinstance(redaction, dict):
        raise ManifestError("invalid prompt redaction")
    if redaction == {"kind": "identity"}:
        return {"schema_version": 1, "turns": turns}
    _object(redaction, {"kind", "replacements"}, "prompt redaction")
    if redaction["kind"] != "literal-redaction-v1" or not isinstance(redaction["replacements"], list):
        raise ManifestError("unsupported prompt redaction")
    replacements: list[tuple[str, str, int]] = []
    sources: set[str] = set()
    for item in redaction["replacements"]:
        _object(item, {"source", "replacement", "expected_count"}, "prompt replacement")
        if not isinstance(item["source"], str) or not item["source"] or not isinstance(item["replacement"], str) or not item["replacement"] or not isinstance(item["expected_count"], int):
            raise ManifestError("invalid prompt replacement")
        if item["source"] in sources:
            raise ManifestError("duplicate prompt redaction source")
        sources.add(item["source"])
        replacements.append((item["source"], item["replacement"], item["expected_count"]))
    if any(a in b or b in a for a, _, _ in replacements for b, _, _ in replacements if a != b):
        raise ManifestError("overlapping prompt redactions")
    if any(any(source in replacement for source, _, _ in replacements) for _, replacement, _ in replacements):
        raise ManifestError("prompt redaction replacement introduces source literal")
    originals = [str(turn["content"]) for turn in turns]
    for source, _, expected_count in replacements:
        if sum(text.count(source) for text in originals) != expected_count:
            raise ManifestError("prompt redaction count mismatch")
    for turn in turns:
        rendered = str(turn["content"])
        for source, replacement, _ in replacements:
            rendered = rendered.replace(source, replacement)
        turn["content"] = rendered
    return {"schema_version": 1, "turns": turns}


def _user_text(source_format: str, record: dict[str, Any]) -> str | None:
    if source_format == "fixture-jsonl-v1":
        return record.get("content") if record.get("role") == "user" and isinstance(record.get("content"), str) else None
    if source_format == "claude-jsonl-v1":
        message = record.get("message")
        if record.get("type") != "user":
            return None
        if not isinstance(message, dict):
            raise ManifestError("invalid Claude user event")
        content = message.get("content")
        if isinstance(content, str):
            return content
        if not isinstance(content, list) or not content:
            raise ManifestError("invalid Claude user content")
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
                raise ManifestError("unsupported Claude user content block")
            parts.append(block["text"])
        return "\n".join(parts)
    payload = record.get("payload")
    return payload.get("message") if record.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "user_message" and isinstance(payload.get("message"), str) else None


def _is_boundary(source_format: str, record: dict[str, Any]) -> bool:
    if source_format == "fixture-jsonl-v1":
        return record.get("role") in {"tool", "result"} or record.get("type") in {"tool_call", "history_action"}
    if source_format == "claude-jsonl-v1":
        content = record.get("message", {}).get("content") if isinstance(record.get("message"), dict) else None
        return isinstance(content, list) and any(isinstance(item, dict) and item.get("type") == "tool_use" for item in content)
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    return (record.get("type") == "response_item" and payload.get("type") in {"function_call", "custom_tool_call", "web_search_call", "tool_search_call"}) or (record.get("type") == "event_msg" and payload.get("type") in {"exec_command_begin", "mcp_tool_call_begin", "patch_apply_begin"})


def _validate_adapter_record(source_format: str, record: dict[str, Any]) -> None:
    """Reject unclassified native operational calls instead of silently skipping them."""
    if source_format != "codex-jsonl-v1":
        return
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return
    kind = payload.get("type")
    if not isinstance(kind, str):
        return
    if record.get("type") == "response_item" and kind.endswith("_call") and kind not in {"function_call", "custom_tool_call", "web_search_call", "tool_search_call"}:
        raise ManifestError("unknown Codex operational action variant")
    if record.get("type") == "event_msg" and kind.endswith("_begin") and ("command" in kind or "tool" in kind or "patch" in kind) and kind not in {"exec_command_begin", "mcp_tool_call_begin", "patch_apply_begin"}:
        raise ManifestError("unknown Codex operational action variant")


def _jsonl_records(data: bytes, name: str) -> list[tuple[bytes, dict[str, Any]]]:
    if not data or not data.endswith(b"\n"):
        raise ManifestError(f"{name} is not complete JSONL")
    records: list[tuple[bytes, dict[str, Any]]] = []
    for line in data.splitlines(keepends=True):
        if line in {b"\n", b"\r\n"}:
            raise ManifestError(f"{name} contains blank JSONL record")
        raw = line[:-1]
        value = _strict_json(raw, name)
        if not isinstance(value, dict):
            raise ManifestError(f"{name} record is not an object")
        records.append((raw, value))
    return records


def _first_jsonl_record(data: bytes, name: str) -> tuple[bytes, dict[str, Any]]:
    newline = data.find(b"\n")
    if newline < 0 or b"\r" in data[:newline + 1]:
        raise ManifestError(f"{name} has partial or CRLF record")
    raw = data[:newline]
    value = _strict_json(raw, name)
    if not isinstance(value, dict):
        raise ManifestError(f"{name} record is not an object")
    return raw, value


def _event_time(record: dict[str, Any]) -> datetime:
    return _z_time(record.get("timestamp"), "source timestamp")


def _recorded_time(record: dict[str, Any]) -> datetime:
    # Established Codex/Claude exports expose one top-level mechanical time;
    # a format carrying an explicit ingestion time must satisfy both clocks.
    return _z_time(record.get("recorded_at", record.get("timestamp")), "source recorded timestamp")


def _read_capture(root: Path, relpath: str, limit: int | None = None) -> bytes:
    fd, value = _open_capture(root, relpath, limit)
    os.close(fd)
    return value


def _open_capture(root: Path, relpath: str, limit: int | None = None) -> tuple[int, bytes]:
    relpath = _path(relpath, "capture path")
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ManifestError("invalid capture root") from exc
    current = root_fd
    try:
        parts = PurePosixPath(relpath).parts
        for component in parts[:-1]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            os.close(current)
            current = next_fd
        final_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        info = os.fstat(final_fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(final_fd)
            raise ManifestError("capture target is not a regular file")
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(final_fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if limit is not None and total > limit:
                os.close(final_fd)
                raise ManifestError("capture JSON exceeds size limit")
            chunks.append(block)
        os.lseek(final_fd, 0, os.SEEK_SET)
        return final_fd, b"".join(chunks)
    except OSError as exc:
        raise ManifestError("unsafe or missing capture path") from exc
    finally:
        os.close(current)


def _strict_json(data: bytes, name: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{name} has UTF-8 BOM")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes, parse_float=_no_float, parse_constant=_bad_constant)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ManifestError(f"invalid {name} JSON") from exc
    return value


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _no_float(value: str) -> None:
    raise ValueError(f"float {value} is forbidden")


def _bad_constant(value: str) -> None:
    raise ValueError(f"constant {value} is forbidden")


def _object(value: Any, fields: set[str], name: str) -> None:
    if not isinstance(value, dict) or set(value) != fields:
        raise ManifestError(f"invalid {name} fields")


def _path(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ManifestError(f"invalid {name}")
    try:
        normalized = value.encode("utf-8").decode("utf-8")
    except UnicodeError as exc:
        raise ManifestError(f"invalid {name}") from exc
    import unicodedata
    if unicodedata.normalize("NFC", normalized) != normalized:
        raise ManifestError(f"invalid {name}")
    if any(part == "" for part in normalized.split("/")):
        raise ManifestError(f"invalid {name}")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ManifestError(f"invalid {name}")
    return normalized


def _hash(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ManifestError(f"invalid {name}")
    return value


def _z_time(value: Any, name: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ManifestError(f"invalid {name}")
    try:
        return parse_rfc3339(value)
    except ManifestError as exc:
        raise ManifestError(f"invalid {name}") from exc


def _stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(runner: SandboxRunner, args: list[str]) -> Any:
    _validate_runner(runner)
    try:
        result = _run_bounded(runner, args, b"")
    except ManifestError as exc:
        raise ManifestError("git capture verification failed") from exc
    if result.returncode != 0:
        raise ManifestError("git capture verification failed")
    return result
