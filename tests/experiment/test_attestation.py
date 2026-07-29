from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import shutil
import stat
import subprocess

import pytest

from session_recall.experiment.attestation import SandboxRunner, TrustedVerifier, verify_provenance
from session_recall.experiment.models import (
    ArtifactSpec,
    CaseManifest,
    ManifestError,
    ProvenanceAttestation,
    canonical_json_bytes,
    sha256_path,
)


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _plugin(tmp_path: Path) -> dict[str, TrustedVerifier]:
    executable = tmp_path / "fake-time-verifier.py"
    fixture = Path(__file__).parents[1] / "fixtures" / "experiment" / "fake_time_verifier.py"
    shutil.copyfile(fixture, executable)
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    trust = tmp_path / "trust.pem"
    trust.write_text("synthetic trust material\n")
    return {
        "fake-time-v1": TrustedVerifier(
            plugin_id="fake-time-v1",
            executable=executable,
            executable_sha256=sha256_path(executable),
            policy_id="synthetic-policy-v1",
            allowed_signer_ids=frozenset({"synthetic-signer"}),
            trust_material_path=trust,
            trust_material_sha256=sha256_path(trust),
            permitted_time_semantics=frozenset({"append_only_recorded_at"}),
        )
    }


def _sandbox() -> SandboxRunner:
    executable = Path("/usr/bin/sandbox-exec")
    return SandboxRunner(
        executable, sha256_path(executable),
        "(version 1) (deny default) (allow process*) (allow file-read*) (allow file-write*) (deny network*)",
    )


def _receipt(capture_root: Path, *, time: datetime = T0 - timedelta(seconds=1)) -> tuple[str, str]:
    path = capture_root / "receipts" / "capture.receipt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json_bytes({
        "verified_system_time": time.isoformat().replace("+00:00", "Z"),
        "time_semantics": "append_only_recorded_at",
        "signer_id": "synthetic-signer",
    }))
    return "receipts/capture.receipt", sha256_path(path)


def _prompt_case(tmp_path: Path) -> tuple[CaseManifest, ArtifactSpec, ProvenanceAttestation, Path]:
    capture_root = tmp_path / "capture"
    source = capture_root / "sources" / "session.jsonl"
    source.parent.mkdir(parents=True)
    first = canonical_json_bytes({
        "timestamp": "2026-07-21T13:27:28Z", "recorded_at": "2026-07-21T13:27:28Z", "type": "event_msg",
        "payload": {"type": "user_message", "message": "Initial requirement"},
    }) + b"\n"
    second = canonical_json_bytes({
        "timestamp": "2026-07-21T13:27:29Z", "recorded_at": "2026-07-21T13:27:29Z", "type": "event_msg",
        "payload": {"type": "user_message", "message": "Important clarification"},
    }) + b"\n"
    boundary = canonical_json_bytes({
        "timestamp": "2026-07-21T13:27:30Z", "recorded_at": "2026-07-21T13:27:30Z", "type": "response_item",
        "payload": {"type": "function_call", "name": "history_search", "arguments": "{}"},
    }) + b"\n"
    source.write_bytes(first + second + boundary)
    turns = []
    for raw, text in ((first, "Initial requirement"), (second, "Important clarification")):
        turns.append({"role": "user", "source_record_sha256": _sha(raw[:-1]), "content": text})
    artifact_bytes = canonical_json_bytes({"schema_version": 1, "turns": turns})
    artifact = ArtifactSpec(
        artifact_id="C01-P01", relpath="prompt.json", kind="prompt", sha256=_sha(artifact_bytes),
        placement="task",
        provenance_id="PV-C01-P01", source_version_sha256=_sha(first + second),
        available_in=frozenset({"R0", "R1", "R2", "oracle"}), temporal_class="prompt",
        valid_time=T0, recorded_time=T0,
        source_adapter="prompt-packet-v1",
    )
    receipt_relpath, receipt_sha = _receipt(capture_root)
    envelope = {
        "schema_version": 1, "kind": "jsonl_prefix", "attestation_id": "AT-C01-P01",
        "provenance_id": artifact.provenance_id, "case_id": "C01", "artifact_id": artifact.artifact_id,
        "source_version_sha256": artifact.source_version_sha256,
        "system_time": "2026-07-21T13:27:29Z",
        "subject": {
            "source_format": "codex-jsonl-v1", "source_relpath": "sources/session.jsonl",
            "source_blob_sha256": sha256_path(source), "prefix_end_offset": len(first + second),
            "prefix_record_count": 2,
            "cutoff": {"kind": "first_tool_or_history_action", "boundary_record_sha256": _sha(boundary[:-1])},
            "derived": {"kind": "prompt_packet_v1", "selection_policy": "all_user_events_before_boundary",
                        "artifact_sha256": artifact.sha256, "redaction": {"kind": "identity"}},
        },
        "time_proof": {"kind": "trusted_plugin", "plugin_id": "fake-time-v1", "policy_id": "synthetic-policy-v1",
                       "receipt_relpath": receipt_relpath, "receipt_sha256": receipt_sha},
    }
    capture = capture_root / "records" / "prompt.json"
    capture.parent.mkdir(parents=True)
    capture.write_bytes(canonical_json_bytes(envelope))
    attestation = ProvenanceAttestation(
        attestation_id="AT-C01-P01", provenance_id=artifact.provenance_id, verifier="jsonl_prefix",
        capture_relpath="records/prompt.json", capture_record_sha256=sha256_path(capture),
        source_version_sha256=artifact.source_version_sha256, system_time=T0 - timedelta(seconds=1),
    )
    manifest = CaseManifest(1, "C01", T0, artifact.artifact_id, (attestation,), (artifact,), (), (), ())
    return manifest, artifact, attestation, capture_root


def test_jsonl_prompt_attestation_reconstructs_all_user_turns_through_real_plugin(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)

    trace = verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), _sandbox())

    assert trace.ok is True
    assert trace.attestation_id == "AT-C01-P01"
    assert trace.source_version_sha256 == artifact.source_version_sha256
    assert trace.capture_record_sha256 == attestation.capture_record_sha256
    assert trace.capture_relpath is None


def test_jsonl_prompt_attestation_rejects_an_omitted_intervening_user_clarification(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    prompt = json.loads((capture_root / "sources/session.jsonl").read_text().splitlines()[0])
    bad_bytes = canonical_json_bytes({"schema_version": 1, "turns": [{
        "role": "user", "source_record_sha256": _sha(canonical_json_bytes(prompt)), "content": "Initial requirement",
    }]})
    bad_artifact = replace(artifact, sha256=_sha(bad_bytes))
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["subject"]["derived"]["artifact_sha256"] = bad_artifact.sha256
    envelope["source_version_sha256"] = bad_artifact.source_version_sha256
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    bad_attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    bad_manifest = replace(manifest, artifacts=(bad_artifact,), provenance_attestations=(bad_attestation,))

    with pytest.raises(ManifestError, match="prompt packet"):
        verify_provenance(bad_manifest, bad_artifact, bad_attestation, capture_root, _plugin(tmp_path), _sandbox())


def test_attestation_rejects_missing_registry_entry(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)

    with pytest.raises(ManifestError, match="trusted verifier"):
        verify_provenance(manifest, artifact, attestation, capture_root, {}, _sandbox())


def test_jsonl_attestation_rejects_backfilled_recorded_time_and_empty_path_component(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    source_path = capture_root / "sources/session.jsonl"
    records = [json.loads(line) for line in source_path.read_text().splitlines()]
    records[1]["recorded_at"] = "2026-07-21T13:27:30Z"
    source_path.write_bytes(b"".join(canonical_json_bytes(item) + b"\n" for item in records))
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["subject"]["source_blob_sha256"] = sha256_path(source_path)
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    manifest = replace(manifest, provenance_attestations=(attestation,))

    with pytest.raises(ManifestError, match="recorded"):
        verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), _sandbox())

    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path / "second")
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["time_proof"]["receipt_relpath"] = "receipts//capture.receipt"
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    bad_attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    with pytest.raises(ManifestError, match="invalid receipt_relpath"):
        verify_provenance(manifest, artifact, bad_attestation, capture_root, _plugin(tmp_path), _sandbox())


def test_attestation_requires_a_pinned_no_network_runner_and_bounds_plugin_stdout(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    with pytest.raises(ManifestError, match="no-network sandbox runner"):
        verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), subprocess.run)

    receipt_path = capture_root / "receipts/capture.receipt"
    receipt = json.loads(receipt_path.read_text())
    receipt["oversized"] = True
    receipt_path.write_bytes(canonical_json_bytes(receipt))
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["time_proof"]["receipt_sha256"] = sha256_path(receipt_path)
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    manifest = replace(manifest, provenance_attestations=(attestation,))
    with pytest.raises(ManifestError, match="stdout exceeds limit"):
        verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), _sandbox())


def test_prompt_redaction_rejects_chaining_instead_of_applying_sequentially(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["subject"]["derived"]["redaction"] = {
        "kind": "literal-redaction-v1",
        "replacements": [
            {"source": "Initial", "replacement": "Important", "expected_count": 1},
            {"source": "Important", "replacement": "Stable", "expected_count": 1},
        ],
    }
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    manifest = replace(manifest, provenance_attestations=(attestation,))

    with pytest.raises(ManifestError, match="introduces source literal"):
        verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), _sandbox())


def test_attestation_rejects_sandbox_comment_bypass_and_registry_key_mismatch(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    with pytest.raises(ManifestError, match="sandbox runner"):
        verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), replace(_sandbox(), profile="; (deny network)"))
    registry = _plugin(tmp_path)
    registry["fake-time-v1"] = replace(registry["fake-time-v1"], plugin_id="different")
    with pytest.raises(ManifestError, match="untrusted verifier plugin"):
        verify_provenance(manifest, artifact, attestation, capture_root, registry, _sandbox())


def test_codex_web_search_is_prompt_boundary_and_claude_text_blocks_are_user_surface(tmp_path):
    manifest, artifact, attestation, capture_root = _prompt_case(tmp_path)
    source = capture_root / "sources/session.jsonl"
    records = [json.loads(line) for line in source.read_text().splitlines()]
    records[-1]["payload"]["type"] = "web_search_call"
    source.write_bytes(b"".join(canonical_json_bytes(item) + b"\n" for item in records))
    envelope_path = capture_root / attestation.capture_relpath
    envelope = json.loads(envelope_path.read_text())
    envelope["subject"]["source_blob_sha256"] = sha256_path(source)
    envelope["subject"]["cutoff"]["boundary_record_sha256"] = _sha(canonical_json_bytes(records[-1]))
    envelope_path.write_bytes(canonical_json_bytes(envelope))
    attestation = replace(attestation, capture_record_sha256=sha256_path(envelope_path))
    manifest = replace(manifest, provenance_attestations=(attestation,))
    assert verify_provenance(manifest, artifact, attestation, capture_root, _plugin(tmp_path), _sandbox()).ok

    from session_recall.experiment.attestation import _user_text
    assert _user_text("claude-jsonl-v1", {"type": "user", "message": {"content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]}}) == "one\ntwo"
    with pytest.raises(ManifestError, match="unsupported Claude"):
        _user_text("claude-jsonl-v1", {"type": "user", "message": {"content": [{"type": "image"}]}})
