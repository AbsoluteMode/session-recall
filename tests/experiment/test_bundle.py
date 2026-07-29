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

from session_recall.experiment.attestation import SandboxRunner, TrustedVerifier
from session_recall.experiment.bundle import (
    audit_bundle,
    lock_bundle,
    materialize_condition,
    seal_layout,
    verify_layout_hash,
)
from session_recall.experiment.models import (
    ArtifactSpec,
    CaseManifest,
    ManifestError,
    ProvenanceAttestation,
    canonical_json_bytes,
    sha256_path,
)


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _registry(tmp_path: Path) -> dict[str, TrustedVerifier]:
    fixture = Path(__file__).parents[1] / "fixtures" / "experiment" / "fake_time_verifier.py"
    executable = tmp_path / "fake-time-verifier.py"
    shutil.copyfile(fixture, executable)
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    trust = tmp_path / "trust.pem"
    trust.write_text("synthetic trust material\n")
    return {"fake-time-v1": TrustedVerifier(
        "fake-time-v1", executable, sha256_path(executable), "synthetic-policy-v1",
        frozenset({"synthetic-signer"}), trust, sha256_path(trust),
        frozenset({"append_only_recorded_at"}),
    )}


def _sandbox() -> SandboxRunner:
    executable = Path("/usr/bin/sandbox-exec")
    return SandboxRunner(executable, sha256_path(executable), "(version 1) (deny default) (allow process*) (allow file-read*) (allow file-write*) (deny network*)")


def _valid_case(tmp_path: Path, history_bytes: bytes | None = None) -> tuple[CaseManifest, Path, Path]:
    capture_root = tmp_path / "capture"
    root = tmp_path / "case"
    root.mkdir()
    (capture_root / "receipts").mkdir(parents=True)
    receipt = capture_root / "receipts/receipt.json"
    receipt.write_bytes(canonical_json_bytes({
        "verified_system_time": "2026-07-21T13:27:29Z",
        "time_semantics": "append_only_recorded_at", "signer_id": "synthetic-signer",
    }))
    artifacts: list[ArtifactSpec] = []
    attestations: list[ProvenanceAttestation] = []
    target_prompt_record = b'{"timestamp":"2026-07-21T13:27:29Z","type":"event_msg","payload":{"message":"target request","type":"user_message"}}\n'
    definitions = [
        ("C01-P01", "task/prompt.json", "prompt", "task", "prompt-packet-v1", {"R0", "R1", "R2", "oracle"}, "prompt"),
        ("C01-R01", "repo/state.json", "repository", "task", "opaque-file-v1", {"R0", "R1", "R2", "oracle"}, "pre_t0"),
        ("C01-T01", "task/context.json", "task", "task", "opaque-file-v1", {"R0", "R1", "R2", "oracle"}, "pre_t0"),
        ("C01-H01", "history/archive.jsonl", "history", "history", "codex-jsonl-v1", {"R1", "R2"}, "pre_t0"),
        ("C01-O01", "oracle/evidence.jsonl", "oracle-history", "oracle_history", "oracle-exact-v1", {"oracle"}, "pre_t0"),
        ("C01-E01", "evaluator/gold.json", "evaluator-ledger", "evaluator", "evaluator-private-v1", {"evaluator"}, "post_t0_evaluator"),
    ]
    for artifact_id, relpath, kind, placement, source_adapter, available, temporal in definitions:
        data = (
            (history_bytes or b'{"recorded_at":"2026-07-21T13:27:29Z","timestamp":"2026-07-21T13:27:29Z","type":"event_msg","payload":{"message":"prior context","type":"user_message"}}\n')
            if source_adapter == "codex-jsonl-v1"
            else (canonical_json_bytes({"schema_version": 1, "turns": [{"role": "user", "source_record_sha256": _sha(target_prompt_record[:-1]), "content": "target request"}]})
                  if source_adapter == "prompt-packet-v1" else (
                      canonical_json_bytes({"schema_version": 1, "evidence_id": artifact_id,
                                            "cursor": "C01-R000001", "session_ref": "opaque-session-1",
                                            "source": "codex", "role": "user", "content": "prior context",
                                            "occurred_at": "2026-07-21T13:27:29Z", "turn_index": 1}) + b"\n"
                      if source_adapter == "oracle-exact-v1" else canonical_json_bytes({"artifact": artifact_id})))
        )
        destination = root / relpath
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        export = capture_root / "exports" / f"{artifact_id}.bin"
        export.parent.mkdir(parents=True, exist_ok=True)
        export.write_bytes(data)
        provenance_id = "PV-" + artifact_id
        artifact = ArtifactSpec(
            artifact_id, relpath, kind, placement, _sha(data), provenance_id, _sha(data), frozenset(available), temporal,
            T0 if temporal == "prompt" else (T0 + timedelta(seconds=1) if temporal == "post_t0_evaluator" else T0 - timedelta(seconds=1)),
            T0 if temporal == "prompt" else (T0 + timedelta(seconds=1) if temporal == "post_t0_evaluator" else T0 - timedelta(seconds=1)),
            source_adapter,
        )
        envelope = {
            "schema_version": 1, "kind": "signed_export", "attestation_id": "AT-" + artifact_id,
            "provenance_id": provenance_id, "case_id": "C01", "artifact_id": artifact_id,
            "source_version_sha256": artifact.source_version_sha256, "system_time": "2026-07-21T13:27:29Z",
            "subject": {"export_relpath": f"exports/{artifact_id}.bin", "export_sha256": _sha(data), "media_type": "application/json"},
            "time_proof": {"kind": "trusted_plugin", "plugin_id": "fake-time-v1", "policy_id": "synthetic-policy-v1",
                           "receipt_relpath": "receipts/receipt.json", "receipt_sha256": sha256_path(receipt)},
        }
        record = capture_root / "records" / f"{artifact_id}.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_bytes(canonical_json_bytes(envelope))
        attestation = ProvenanceAttestation("AT-" + artifact_id, provenance_id, "signed_export", f"records/{artifact_id}.json", sha256_path(record), artifact.source_version_sha256, T0 - timedelta(seconds=1))
        artifacts.append(artifact)
        attestations.append(attestation)
    return CaseManifest(1, "C01", T0, "C01-P01", tuple(attestations), tuple(artifacts), (), (), ("FORBIDDEN",)), root, capture_root


def test_audit_rejects_undeclared_file_and_symlink(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    (root / "extra.txt").write_text("leak")
    (root / "link").symlink_to(root / manifest.artifacts[0].relpath)

    report = audit_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox())

    assert report.ok is False
    assert [(item.code, item.relpath) for item in report.findings] == [
        ("undeclared_file", "extra.txt"), ("symlink", "link"),
    ]


def test_audit_rejects_hash_forbidden_pattern_and_invalid_provenance(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    (root / manifest.artifacts[1].relpath).write_text("FORBIDDEN")

    report = audit_bundle(root, manifest, capture_root, {}, _sandbox())

    assert report.ok is False
    assert {item.code for item in report.findings} >= {"hash_mismatch", "forbidden_pattern", "provenance"}


def test_audit_rejects_missing_prompt_and_artifacts_with_nonpre_t0_times(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    (root / manifest.artifacts[0].relpath).unlink()
    invalid = replace(manifest.artifacts[1], valid_time=T0, recorded_time=T0)
    bad_manifest = replace(manifest, artifacts=(manifest.artifacts[0], invalid, *manifest.artifacts[2:]))

    report = audit_bundle(root, bad_manifest, capture_root, _registry(tmp_path), _sandbox())

    assert {item.code for item in report.findings} >= {"missing_prompt", "missing_file", "invalid_time"}


def test_audit_rejects_a_missing_capture_root(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    shutil.rmtree(capture_root)

    report = audit_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox())

    assert report.ok is False
    assert {item.code for item in report.findings} == {"provenance"}


def test_audit_and_materialization_reject_evaluator_placement_exposed_to_agents(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    unsafe = replace(manifest.artifacts[1], placement="evaluator")
    manifest = replace(manifest, artifacts=(manifest.artifacts[0], unsafe, *manifest.artifacts[2:]))

    report = audit_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox())

    assert ("invalid_placement", unsafe.relpath) in {(item.code, item.relpath) for item in report.findings}


def test_audit_rejects_an_unclassified_placement_instead_of_mounting_it_as_task_data(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    unknown = replace(manifest.artifacts[1], placement="private_evaluator")
    manifest = replace(manifest, artifacts=(manifest.artifacts[0], unknown, *manifest.artifacts[2:]))

    report = audit_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox())

    assert ("invalid_placement", unknown.relpath) in {(item.code, item.relpath) for item in report.findings}


@pytest.mark.parametrize(
    ("condition", "agent_history", "builder_history"),
    [("R0", False, False), ("R1", True, False), ("R2", False, True), ("oracle", False, True)],
)
def test_materialize_condition_places_history_on_the_correct_side(tmp_path, condition, agent_history, builder_history):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")

    layout = materialize_condition(locked, condition, tmp_path / condition)

    assert (layout.agent_root / "history").exists() is agent_history
    history_name = "oracle-history" if condition == "oracle" else "history"
    assert (layout.builder_root / history_name).exists() is builder_history
    assert not layout.service_root.exists()
    assert not any("evaluator" in str(path) for path in layout.root.rglob("*"))
    assert layout.sealed is (condition in {"R0", "R1"})
    assert verify_layout_hash(layout) is (condition in {"R0", "R1"})


def test_bundle_and_layout_seal_causal_identity_and_stable_history_ids(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    r1 = materialize_condition(locked, "R1", tmp_path / "r1")
    r2 = materialize_condition(locked, "R2", tmp_path / "r2")

    assert locked.case_id == r1.case_id == r2.case_id == manifest.case_id
    assert locked.t0 == r1.t0 == r2.t0 == manifest.t0
    prompt = next(item for item in manifest.artifacts if item.artifact_id == manifest.prompt_artifact_id)
    assert locked.prompt_sha256 == r1.prompt_sha256 == r2.prompt_sha256 == prompt.sha256
    artifact_map = json.loads((r1.agent_root / "artifact-map.json").read_bytes())
    assert artifact_map["C01-H01"]["evidence_id"] == "C01-H01"
    assert artifact_map["C01-H01"]["area"] == "history"
    assert artifact_map["C01-R01"]["area"] == "repository"
    assert artifact_map["C01-T01"]["area"] == "task"
    r1_sources = json.loads((r1.builder_root / "source-map.json").read_bytes())["sources"]
    r2_sources = json.loads((r2.builder_root / "source-map.json").read_bytes())["sources"]
    assert r1_sources[0]["artifact_id"] == r2_sources[0]["evidence_id"] == "C01-H01"
    assert r1_sources[0]["source_adapter"] == r2_sources[0]["source_adapter"] == "codex-jsonl-v1"
    assert json.loads((locked.root / "LOCK.json").read_bytes())["prompt_sha256"] == prompt.sha256
    assert json.loads((r1.root / "LAYOUT.json").read_bytes())["t0"] == "2026-07-21T13:27:30Z"


def test_materialization_refuses_nonempty_output_and_sealing_detects_mutation(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout_root = tmp_path / "R2"
    layout = materialize_condition(locked, "R2", layout_root)
    with pytest.raises(ValueError, match="fresh"):
        materialize_condition(locked, "R2", layout_root)
    with pytest.raises(ValueError, match="profile hash"):
        seal_layout(layout)
    sealed = seal_layout(layout, "a" * 64)
    assert verify_layout_hash(sealed) is True
    target = next(path for path in sealed.builder_root.rglob("*") if path.is_file())
    target.chmod(0o644)
    target.write_bytes(b"mutation")
    assert verify_layout_hash(sealed) is False
    layout_file = sealed.root / "LAYOUT.json"
    layout_file.chmod(0o644)
    payload = json.loads(layout_file.read_text())
    payload["files"] = {path.relative_to(sealed.root).as_posix(): sha256_path(path) for path in sealed.root.rglob("*") if path.is_file() and path.name != "LAYOUT.json"}
    layout_file.write_bytes(canonical_json_bytes(payload))
    assert verify_layout_hash(sealed) is False


def test_lock_rechecks_mutation_after_audit_and_materialize_rechecks_locked_bytes(tmp_path, monkeypatch):
    import session_recall.experiment.bundle as bundle

    manifest, root, capture_root = _valid_case(tmp_path)
    original_audit = bundle.audit_bundle
    def mutate_after_audit(*args, **kwargs):
        report = original_audit(*args, **kwargs)
        (root / manifest.artifacts[1].relpath).write_bytes(b"mutated after audit")
        return report
    monkeypatch.setattr(bundle, "audit_bundle", mutate_after_audit)
    with pytest.raises(ManifestError, match="changed during verified copy"):
        lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")

    monkeypatch.setattr(bundle, "audit_bundle", original_audit)
    second = tmp_path / "second"
    second.mkdir()
    manifest, root, capture_root = _valid_case(second)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path / "second"), _sandbox(), tmp_path / "second/locked")
    target = locked.root / manifest.artifacts[1].relpath
    target.chmod(0o644)
    target.write_bytes(b"tampered locked bytes")
    with pytest.raises(ManifestError, match="locked artifact hash"):
        materialize_condition(locked, "R0", tmp_path / "second/layout")


def test_layout_inventory_detects_mode_mutation(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    layout.agent_root.chmod(0o755)
    assert verify_layout_hash(layout) is False


def test_seal_rejects_projected_fixed_input_mutated_before_r2_profile_seal(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R2", tmp_path / "layout")
    target = next(path for path in layout.builder_root.rglob("*") if path.is_file() and path.name != "source-map.json")
    target.write_bytes(b"changed before profile seal")

    with pytest.raises(ManifestError, match="expected fixed input"):
        seal_layout(layout, "a" * 64)


def test_seal_rejects_generated_mapping_mutated_before_oracle_profile_seal(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "oracle", tmp_path / "layout")
    target = layout.builder_root / "source-map.json"
    target.write_bytes(b"substituted generated map")

    with pytest.raises(ManifestError, match="expected fixed input"):
        seal_layout(layout, "a" * 64)


def test_verified_copy_refuses_symlinked_destination_parent(tmp_path):
    import session_recall.experiment.bundle as bundle

    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "input.bin").write_bytes(b"input")
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination_root / "parent").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ManifestError, match="unsafe destination"):
        bundle._copy_verified(source_root, "input.bin", destination_root, "parent/output.bin", _sha(b"input"))
    assert not (outside / "output.bin").exists()


def test_verified_copy_completes_short_writes(tmp_path, monkeypatch):
    import session_recall.experiment.bundle as bundle

    source_root = tmp_path / "source"
    source_root.mkdir()
    data = b"short writes must be completed"
    (source_root / "input.bin").write_bytes(data)
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    real_write = bundle.os.write
    def short_write(fd, value):
        return real_write(fd, memoryview(value)[:1])
    monkeypatch.setattr(bundle.os, "write", short_write)

    bundle._copy_verified(source_root, "input.bin", destination_root, "output.bin", _sha(data))
    assert (destination_root / "output.bin").read_bytes() == data


def test_materialize_rejects_direct_locked_bundle_path_escape_before_writing(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    escaped = replace(locked.artifacts[0], relpath="../../../escaped")
    unsafe = replace(locked, artifacts=(escaped, *locked.artifacts[1:]))

    with pytest.raises(ManifestError, match="provenance-issued capability|locked artifact invariant"):
        materialize_condition(unsafe, "R0", tmp_path / "layout")
    assert not (tmp_path / "escaped").exists()


def test_seal_rejects_direct_layout_with_a_builder_outside_the_layout_root(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R2", tmp_path / "layout")
    unsafe = replace(layout, builder_root=tmp_path / "outside")

    with pytest.raises(ManifestError, match="layout roots"):
        seal_layout(unsafe, "a" * 64)


def test_materialization_rejects_a_reconstructed_or_forged_locked_bundle(tmp_path):
    manifest, root, capture_root = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture_root, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    reconstructed = replace(locked, lock_capability="forged-capability")

    with pytest.raises(ManifestError, match="provenance-issued capability"):
        materialize_condition(reconstructed, "R1", tmp_path / "layout")
