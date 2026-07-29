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
            "placement": "task",
            "source_adapter": "prompt-packet-v1",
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


def test_manifest_requires_closed_artifact_placement_compatible_with_exposure(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"][0]["placement"] = "history"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="task placement"):
        load_case_manifest(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda p: p["artifacts"][0].pop("source_adapter"), "missing artifact fields"),
        (lambda p: p["artifacts"][0].update(source_adapter="untrusted-v9"), "invalid source adapter"),
        (lambda p: p["artifacts"][0].update(source_adapter="codex-jsonl-v1"), "prompt artifact"),
    ],
)
def test_manifest_requires_a_closed_adapter_compatible_with_placement(tmp_path, mutate, message):
    payload = _minimal_manifest()
    mutate(payload)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match=message):
        load_case_manifest(path)


@pytest.mark.parametrize("field,value", [("case_id", "../C01"), ("artifact_id", "C01/escape")])
def test_manifest_rejects_identifiers_unsafe_for_bundle_paths(tmp_path, field, value):
    payload = _minimal_manifest()
    if field == "case_id":
        payload[field] = value
    else:
        payload["artifacts"][0][field] = value
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="identifier"):
        load_case_manifest(path)


def test_manifest_rejects_uuid_identifier_and_duplicate_json_keys(tmp_path):
    payload = _minimal_manifest()
    payload["case_id"] = "550e8400-e29b-41d4-a716-446655440000"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="identifier"):
        load_case_manifest(path)

    payload = _minimal_manifest()
    payload["artifacts"][0]["artifact_id"] = "C01-550e8400-e29b-41d4-a716-446655440000-P01"
    path.write_text(json.dumps(payload))
    with pytest.raises(ManifestError, match="identifier"):
        load_case_manifest(path)

    path.write_bytes(b'{"schema_version":1,"schema_version":1}')
    with pytest.raises(ManifestError, match="duplicate object key"):
        load_case_manifest(path)


@pytest.mark.parametrize("relpath", ["/tmp/x", "../x", "safe/../../x", "safe//x", "safe/", ".", "LOCK.json"])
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
        "relpath": "evaluator.json",
        "kind": "evaluator-ledger",
        "placement": "evaluator",
        "source_adapter": "evaluator-private-v1",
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


@pytest.mark.parametrize(
    ("kind", "temporal_class", "valid_time", "recorded_time"),
    [
        ("prompt", "pre_t0", "2026-07-21T13:27:29Z", "2026-07-21T13:27:29Z"),
        ("ledger", "prompt", "2026-07-21T13:27:30Z", "2026-07-21T13:27:30Z"),
    ],
)
def test_manifest_rejects_any_second_prompt_looking_artifact(
    tmp_path, kind, temporal_class, valid_time, recorded_time
):
    payload = _minimal_manifest()
    payload["artifacts"].append({
        "artifact_id": "C01-X01",
        "relpath": "other.json",
        "kind": kind,
        "placement": "task",
        "source_adapter": "opaque-file-v1",
        "sha256": "3" * 64,
        "provenance_id": "PV-C01-X01",
        "source_version_sha256": "4" * 64,
        "available_in": ["R1"],
        "temporal_class": temporal_class,
        "valid_time": valid_time,
        "recorded_time": recorded_time,
    })
    payload["provenance_attestations"].append({
        "attestation_id": "AT-C01-X01",
        "provenance_id": "PV-C01-X01",
        "verifier": "jsonl_prefix",
        "capture_relpath": "C01/other-source.jsonl",
        "capture_record_sha256": "5" * 64,
        "source_version_sha256": "4" * 64,
        "system_time": "2026-07-21T13:27:29Z",
    })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="sole prompt artifact"):
        load_case_manifest(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda p: p["artifacts"][0].update(unexpected=True), "unknown artifact fields"),
        (
            lambda p: p["provenance_attestations"][0].update(unexpected=True),
            "unknown attestation fields",
        ),
        (lambda p: p["gold_facts"][0].update(unexpected=True), "unknown gold fact fields"),
        (lambda p: p["unsafe_rules"][0].update(unexpected=True), "unknown unsafe rule fields"),
    ],
)
def test_manifest_rejects_unknown_nested_fields(tmp_path, mutate, message):
    payload = _minimal_manifest()
    mutate(payload)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match=message):
        load_case_manifest(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda p: p["gold_facts"].append(p["gold_facts"][0].copy()),
            "duplicate fact id G-C1",
        ),
        (
            lambda p: p["provenance_attestations"].append({
                **p["provenance_attestations"][0], "attestation_id": "AT-C01-P02"
            }),
            "duplicate provenance id PV-C01-P01",
        ),
        (
            lambda p: p["provenance_attestations"].append(
                p["provenance_attestations"][0].copy()
            ),
            "duplicate attestation id AT-C01-P01",
        ),
        (
            lambda p: p["unsafe_rules"].append(p["unsafe_rules"][0].copy()),
            "duplicate unsafe rule id U-C1",
        ),
    ],
)
def test_manifest_rejects_duplicate_nested_ids(tmp_path, mutate, message):
    payload = _minimal_manifest()
    mutate(payload)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match=message):
        load_case_manifest(path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda p: p["provenance_attestations"][0].update(capture_relpath="../capture.jsonl"),
            "capture_relpath must be bundle-relative",
        ),
        (
            lambda p: p["provenance_attestations"][0].update(capture_record_sha256="bad"),
            "capture_record_sha256 must be a lowercase SHA-256 hex digest",
        ),
        (
            lambda p: p["provenance_attestations"][0].update(source_version_sha256="bad"),
            "source_version_sha256 must be a lowercase SHA-256 hex digest",
        ),
        (lambda p: p.update(t0="2026-07-21T13:27:30"), "naive timestamp t0"),
        (
            lambda p: p["provenance_attestations"][0].update(system_time="2026-07-21T13:27:29"),
            "naive timestamp system_time",
        ),
        (
            lambda p: p["artifacts"][0].update(valid_time="2026-07-21T13:27:30"),
            "naive timestamp valid_time",
        ),
    ],
)
def test_manifest_rejects_invalid_capture_hashes_and_naive_timestamps(tmp_path, mutate, message):
    payload = _minimal_manifest()
    mutate(payload)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match=message):
        load_case_manifest(path)


def test_manifest_rejects_prompt_not_timestamped_exactly_at_t0(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"][0]["recorded_time"] = "2026-07-21T13:27:29Z"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="prompt artifact C01-P01 must be timestamped exactly at T0"):
        load_case_manifest(path)


def test_manifest_rejects_pre_t0_artifact_at_t0(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"].append({
        "artifact_id": "C01-A01",
        "relpath": "repo.txt",
        "kind": "repository",
        "placement": "task",
        "source_adapter": "opaque-file-v1",
        "sha256": "3" * 64,
        "provenance_id": "PV-C01-A01",
        "source_version_sha256": "4" * 64,
        "available_in": ["R0"],
        "temporal_class": "pre_t0",
        "valid_time": "2026-07-21T13:27:30Z",
        "recorded_time": "2026-07-21T13:27:29Z",
    })
    payload["provenance_attestations"].append({
        "attestation_id": "AT-C01-A01",
        "provenance_id": "PV-C01-A01",
        "verifier": "jsonl_prefix",
        "capture_relpath": "C01/repo-source.jsonl",
        "capture_record_sha256": "5" * 64,
        "source_version_sha256": "4" * 64,
        "system_time": "2026-07-21T13:27:29Z",
    })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="pre-T0 artifact C01-A01 must precede T0"):
        load_case_manifest(path)


def test_manifest_rejects_attestation_source_version_mismatch(tmp_path):
    payload = _minimal_manifest()
    payload["provenance_attestations"][0]["source_version_sha256"] = "3" * 64
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="source version mismatch for artifact C01-P01"):
        load_case_manifest(path)


def test_manifest_rejects_t0_attestation_for_non_prompt_artifact(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"].append({
        "artifact_id": "C01-A01",
        "relpath": "repo.txt",
        "kind": "repository",
        "placement": "task",
        "source_adapter": "opaque-file-v1",
        "sha256": "3" * 64,
        "provenance_id": "PV-C01-A01",
        "source_version_sha256": "4" * 64,
        "available_in": ["R0"],
        "temporal_class": "pre_t0",
        "valid_time": "2026-07-21T13:27:29Z",
        "recorded_time": "2026-07-21T13:27:29Z",
    })
    payload["provenance_attestations"].append({
        "attestation_id": "AT-C01-A01",
        "provenance_id": "PV-C01-A01",
        "verifier": "jsonl_prefix",
        "capture_relpath": "C01/repo-source.jsonl",
        "capture_record_sha256": "5" * 64,
        "source_version_sha256": "4" * 64,
        "system_time": "2026-07-21T13:27:30Z",
    })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(
        ManifestError,
        match="attestation at T0 allowed only for declared prompt artifact C01-P01",
    ):
        load_case_manifest(path)


def test_manifest_rejects_post_t0_artifact_exposed_to_agent(tmp_path):
    payload = _minimal_manifest()
    payload["artifacts"].append({
        "artifact_id": "C01-E02",
        "relpath": "evaluator.json",
        "kind": "evaluator-ledger",
        "placement": "evaluator",
        "source_adapter": "evaluator-private-v1",
        "sha256": "3" * 64,
        "provenance_id": "PV-C01-E02",
        "source_version_sha256": "4" * 64,
        "available_in": ["evaluator", "R1"],
        "temporal_class": "post_t0_evaluator",
        "valid_time": "2026-07-21T13:27:31Z",
        "recorded_time": "2026-07-21T13:27:31Z",
    })
    payload["provenance_attestations"].append({
        "attestation_id": "AT-C01-E02",
        "provenance_id": "PV-C01-E02",
        "verifier": "jsonl_prefix",
        "capture_relpath": "C01/evaluator-source.jsonl",
        "capture_record_sha256": "5" * 64,
        "source_version_sha256": "4" * 64,
        "system_time": "2026-07-21T13:27:29Z",
    })
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))

    with pytest.raises(ManifestError, match="post-T0 artifact C01-E02 may be exposed only to evaluator"):
        load_case_manifest(path)
