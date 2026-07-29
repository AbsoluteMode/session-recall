from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json

import pytest

from session_recall.experiment.bundle import lock_bundle, materialize_condition
from session_recall.experiment.lineage import (
    SourceRecord,
    _validate_record,
    build_corpus_lineage,
    verify_corpus_lineage,
)
from session_recall.experiment.lineage import LineageSource
from session_recall.experiment.models import ManifestError, canonical_json_bytes
from tests.experiment.test_bundle import _registry, _sandbox, _valid_case


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record(message: str, when: str = "2026-07-21T13:27:29Z") -> bytes:
    return canonical_json_bytes({
        "recorded_at": when,
        "timestamp": when,
        "type": "event_msg",
        "payload": {"message": message, "type": "user_message"},
    }) + b"\n"


def _layouts(tmp_path, *, r1_bytes: bytes | None = None, r2_bytes: bytes | None = None):
    root = tmp_path / "input"
    root.mkdir(parents=True)
    manifest, case_root, capture_root = _valid_case(root, history_bytes=r1_bytes)
    locked = lock_bundle(case_root, manifest, capture_root, _registry(root), _sandbox(), root / "locked")
    r1 = materialize_condition(locked, "R1", tmp_path / "R1")
    r2 = materialize_condition(locked, "R2", tmp_path / "R2")
    if r2_bytes is not None:
        target = r2.builder_root / "history/C01-H01/archive.jsonl"
        target.write_bytes(r2_bytes)
    return locked, r1, r2


def test_corpus_lineage_is_path_independent_and_uses_stable_artifact_ids(tmp_path):
    locked, r1, r2 = _layouts(tmp_path / "first")
    proof, digest = build_corpus_lineage(r1, r2)
    other_r1 = materialize_condition(locked, "R1", tmp_path / "second/R1")
    other_r2 = materialize_condition(locked, "R2", tmp_path / "second/R2")
    other_proof, other_digest = build_corpus_lineage(other_r1, other_r2)

    assert digest == other_digest
    assert proof.corpus_lineage_sha256 == other_proof.corpus_lineage_sha256
    assert proof.sources[0].artifact_id == proof.sources[0].evidence_id == "C01-H01"
    assert proof.records[0].cursor == "C01-R000001"
    assert proof.records[0].byte_offset == 0
    assert proof.records[0].byte_length == len(_record("prior context"))
    assert verify_corpus_lineage(proof, digest).corpus_lineage_sha256 == proof.corpus_lineage_sha256


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r1, r2: (r2.builder_root / "history/C01-H01/archive.jsonl").write_bytes(_record("different")),
        lambda r1, r2: (r2.builder_root / "source-map.json").write_bytes(canonical_json_bytes({
            **json.loads((r2.builder_root / "source-map.json").read_bytes()),
            "sources": [{**json.loads((r2.builder_root / "source-map.json").read_bytes())["sources"][0], "source_adapter": "claude-jsonl-v1"}],
        })),
        lambda r1, r2: (r2.builder_root / "source-map.json").write_bytes(canonical_json_bytes({
            **json.loads((r2.builder_root / "source-map.json").read_bytes()), "t0": "2026-07-21T13:27:31Z",
        })),
    ],
)
def test_corpus_lineage_rejects_r1_r2_identity_or_source_mismatch(tmp_path, mutate):
    _, r1, r2 = _layouts(tmp_path)
    mutate(r1, r2)

    with pytest.raises(ManifestError):
        build_corpus_lineage(r1, r2)


@pytest.mark.parametrize(
    "record",
    [_record("at t0", "2026-07-21T13:27:30Z"), _record("after", "2026-07-21T13:27:31Z")],
)
def test_corpus_lineage_rejects_t0_or_later_records(tmp_path, record):
    _, r1, r2 = _layouts(tmp_path, r1_bytes=record, r2_bytes=record)

    with pytest.raises(ManifestError, match="before T0"):
        build_corpus_lineage(r1, r2)


def test_lineage_compares_fractional_rfc3339_instants_exactly():
    exact_t0 = datetime(2026, 7, 21, 13, 27, 30, 291000, tzinfo=UTC)
    before = json.loads(_record("before", "2026-07-21T13:27:30.100Z"))
    equal = json.loads(_record("equal", "2026-07-21T13:27:30.291Z"))
    after = json.loads(_record("after", "2026-07-21T13:27:30.292Z"))
    _validate_record("codex-jsonl-v1", before, exact_t0)
    for record in (equal, after):
        with pytest.raises(ManifestError, match="before T0"):
            _validate_record("codex-jsonl-v1", record, exact_t0)


def test_lineage_proof_needs_its_external_digest_and_cannot_leak_paths(tmp_path):
    _, r1, r2 = _layouts(tmp_path)
    proof, digest = build_corpus_lineage(r1, r2)
    assert "/" not in canonical_json_bytes(proof.canonical()).decode("utf-8")
    assert "uuid" not in canonical_json_bytes(proof.canonical()).decode("utf-8").casefold()

    tampered = replace(proof, corpus_lineage_sha256="b" * 64)
    with pytest.raises(ManifestError, match="external digest"):
        verify_corpus_lineage(tampered, digest)


def test_lineage_rejects_private_identifier_in_a_source_map(tmp_path):
    _, r1, r2 = _layouts(tmp_path)
    source_map = json.loads((r2.builder_root / "source-map.json").read_bytes())
    source_map["sources"][0]["condition_relpath"] = "builder/history/550e8400-e29b-41d4-a716-446655440000/archive.jsonl"
    (r2.builder_root / "source-map.json").write_bytes(canonical_json_bytes(source_map))

    with pytest.raises(ManifestError, match="private identifier"):
        build_corpus_lineage(r1, r2)


def test_lineage_rejects_fabricated_layout_prompt_record_and_extra_history_bytes(tmp_path):
    locked, r1, r2 = _layouts(tmp_path / "fabricated")
    fake_r1 = replace(r1, locked_root=tmp_path / "not-a-lock")
    with pytest.raises(ManifestError, match="sealed|genuine"):
        build_corpus_lineage(fake_r1, r2)

    extra = r2.builder_root / "history" / "C01-extra" / "unlisted.jsonl"
    extra.parent.mkdir()
    extra.write_bytes(_record("unlisted"))
    with pytest.raises(ManifestError, match="unproven bytes"):
        build_corpus_lineage(r1, r2)

    prompt_raw = b'{"timestamp":"2026-07-21T13:27:29Z","type":"event_msg","payload":{"message":"target request","type":"user_message"}}\n'
    _, prompt_r1, prompt_r2 = _layouts(tmp_path / "prompt", r1_bytes=prompt_raw, r2_bytes=prompt_raw)
    with pytest.raises(ManifestError, match="target prompt"):
        build_corpus_lineage(prompt_r1, prompt_r2)


def test_lineage_rejects_an_overflow_cursor_even_with_an_external_digest(tmp_path):
    _, r1, r2 = _layouts(tmp_path)
    proof, digest = build_corpus_lineage(r1, r2)
    overflow = replace(proof, records=(replace(proof.records[0], cursor="C01-R1000000"),))
    with pytest.raises(ManifestError, match="cursor"):
        verify_corpus_lineage(overflow, digest)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda proof: replace(proof, sources=(replace(proof.sources[0], byte_size=True),)),
        lambda proof: replace(proof, sources=(replace(proof.sources[0], record_count=1.5),)),
        lambda proof: replace(proof, sources=(replace(proof.sources[0], artifact_id=[]),)),
        lambda proof: replace(proof, sources=(proof.sources[0], LineageSource("C01-H02", "C01-H02", proof.sources[0].source_adapter, proof.sources[0].artifact_sha256, 1, 1))),
    ],
)
def test_proof_validation_never_raises_type_error_for_malformed_source_shapes(tmp_path, mutate):
    _, r1, r2 = _layouts(tmp_path)
    proof, digest = build_corpus_lineage(r1, r2)
    with pytest.raises(ManifestError):
        verify_corpus_lineage(mutate(proof), digest)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda proof: replace(proof, records=(replace(proof.records[0], cursor=[]),)),
        lambda proof: replace(proof, records=(replace(proof.records[0], artifact_id=[]),)),
        lambda proof: replace(proof, records=(replace(proof.records[0], evidence_id=[]),)),
        lambda proof: replace(proof, records=(replace(proof.records[0], source_adapter=[]),)),
        lambda proof: replace(proof, records=(replace(proof.records[0], record_sha256=[]),)),
    ],
)
def test_proof_validation_never_raises_type_error_for_malformed_record_scalars(tmp_path, mutate):
    _, r1, r2 = _layouts(tmp_path)
    proof, digest = build_corpus_lineage(r1, r2)

    with pytest.raises(ManifestError):
        verify_corpus_lineage(mutate(proof), digest)


@pytest.mark.parametrize(
    ("adapter", "record"),
    [
        ("codex-jsonl-v1", {
            "timestamp": "2026-07-21T13:27:29Z",
            "type": "event_msg",
            "payload": {"type": "token_count"},
        }),
        ("codex-jsonl-v1", {
            "timestamp": "2026-07-21T13:27:29Z",
            "type": "response_item",
            "payload": {"type": "function_call"},
        }),
        ("codex-jsonl-v1", {
            "timestamp": "2026-07-21T13:27:29Z",
            "type": "session_meta",
            "payload": {},
        }),
        ("claude-jsonl-v1", {
            "timestamp": "2026-07-21T13:27:29Z",
            "type": "user",
            "message": {"role": "user", "content": [7]},
        }),
        ("claude-jsonl-v1", {
            "timestamp": "2026-07-21T13:27:29Z",
            "type": "assistant",
            "message": {"role": "assistant", "content": []},
        }),
    ],
)
def test_native_adapters_reject_underspecified_or_malformed_variants(adapter, record):
    with pytest.raises(ManifestError):
        _validate_record(adapter, record, T0)


def test_lineage_rejects_a_nonnumeric_codex_message(tmp_path):
    bad = canonical_json_bytes({
        "timestamp": "2026-07-21T13:27:29Z", "recorded_at": "2026-07-21T13:27:29Z",
        "type": "event_msg", "payload": {"type": "user_message", "message": 7},
    }) + b"\n"
    _, r1, r2 = _layouts(tmp_path, r1_bytes=bad, r2_bytes=bad)
    with pytest.raises(ManifestError, match="event message"):
        build_corpus_lineage(r1, r2)
