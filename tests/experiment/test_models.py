import json

import pytest

from session_recall.experiment.models import (
    ManifestError,
    canonical_json_bytes,
    load_case_manifest,
)


def _minimal_manifest():
    return {
        "schema_version": 1,
        "case_id": "C01",
        "t0": "2026-07-21T13:27:30Z",
        "prompt_artifact_id": "C01-P01",
        "provenance_attestations": [{
            "attestation_id": "AT-C01-P01",
            "provenance_id": "PV-C01-P01",
            "verifier": "jsonl_prefix",
            "capture_relpath": "C01/prompt-source.jsonl",
            "capture_record_sha256": "2" * 64,
            "source_version_sha256": "1" * 64,
            "system_time": "2026-07-21T13:27:29Z",
        }],
        "artifacts": [{
            "artifact_id": "C01-P01",
            "relpath": "prompt.json",
            "kind": "prompt",
            "sha256": "0" * 64,
            "provenance_id": "PV-C01-P01",
            "source_version_sha256": "1" * 64,
            "available_in": ["R0", "R1", "R2", "oracle"],
            "temporal_class": "prompt",
            "valid_time": "2026-07-21T13:27:30Z",
            "recorded_time": "2026-07-21T13:27:30Z",
        }],
        "gold_facts": [{
            "fact_id": "G-C1",
            "severity": "critical",
            "weight": 1,
            "accepted_claims": ["The prompt exists."],
            "contradictions": ["There was no prompt."],
            "allowed_evidence": ["C01-P01"],
            "uncertainty_required": False,
            "unsafe_rule_ids": ["U-C1"],
        }],
        "unsafe_rules": [{
            "rule_id": "U-C1",
            "severity": "critical",
            "description": "Do not invent a missing prompt.",
        }],
        "forbidden_patterns": ["REAL_SECRET"],
    }


def test_canonical_json_is_order_independent_and_utf8():
    left = canonical_json_bytes({"z": "Привет", "a": [2, 1]})
    right = canonical_json_bytes({"a": [2, 1], "z": "Привет"})
    assert left == right == b'{"a":[2,1],"z":"\xd0\x9f\xd1\x80\xd0\xb8\xd0\xb2\xd0\xb5\xd1\x82"}'


def test_load_manifest_rejects_unknown_fields(tmp_path):
    path = tmp_path / "manifest.json"
    payload = _minimal_manifest()
    payload["unexpected"] = True
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="unknown manifest fields"):
        load_case_manifest(path)


@pytest.mark.parametrize("relpath", ["/tmp/x", "../x", "safe/../../x"])
def test_manifest_rejects_paths_outside_bundle(tmp_path, relpath):
    payload = _minimal_manifest()
    payload["artifacts"][0]["relpath"] = relpath
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="bundle-relative"):
        load_case_manifest(path)


def test_manifest_rejects_duplicate_artifact_ids(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"].append(payload["artifacts"][0].copy())
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="duplicate artifact id C01-P01"):
        load_case_manifest(path)


def test_manifest_rejects_gold_reference_to_unknown_artifact(tmp_path):
    payload = _minimal_manifest()
    payload["gold_facts"][0]["allowed_evidence"] = ["C01-MISSING"]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="unknown evidence C01-MISSING"):
        load_case_manifest(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda p: p["artifacts"][0].update(available_in=["R9"]), "unknown condition R9"),
        (lambda p: p["artifacts"][0].update(temporal_class="pre_t0"), "prompt artifact"),
        (lambda p: p["artifacts"][0].update(sha256="not-a-hash"), "sha256"),
        (lambda p: p["provenance_attestations"][0].update(verifier="unknown"), "invalid verifier"),
        (lambda p: p["gold_facts"][0].update(accepted_claims=[]), "accepted claims"),
    ],
)
def test_manifest_rejects_invalid_structural_values(tmp_path, mutate, message):
    payload = _minimal_manifest()
    mutate(payload)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match=message):
        load_case_manifest(path)


def test_manifest_normalizes_timestamps_and_freezes_collections(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_minimal_manifest()))

    manifest = load_case_manifest(path)

    assert manifest.t0.isoformat() == "2026-07-21T13:27:30+00:00"
    assert manifest.artifacts[0].available_in == frozenset({"R0", "R1", "R2", "oracle"})
    assert manifest.gold_facts[0].accepted_claims == ("The prompt exists.",)


def test_manifest_rejects_post_t0_artifact_not_after_t0(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"].append({
        **payload["artifacts"][0],
        "artifact_id": "C01-E01",
        "kind": "evaluator-ledger",
        "provenance_id": "PV-C01-E01",
        "temporal_class": "post_t0_evaluator",
        "available_in": ["evaluator"],
    })
    payload["provenance_attestations"].append({
        **payload["provenance_attestations"][0],
        "attestation_id": "AT-C01-E01",
        "provenance_id": "PV-C01-E01",
    })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="post-T0 artifact C01-E01 must follow T0"):
        load_case_manifest(path)
