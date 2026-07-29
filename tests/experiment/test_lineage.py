from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json

import pytest

from session_recall.experiment.bundle import ConditionLayout, seal_layout
from session_recall.experiment.lineage import (
    build_corpus_lineage,
    verify_corpus_lineage,
)
from session_recall.experiment.models import ManifestError, canonical_json_bytes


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
    r1_bytes = r1_bytes if r1_bytes is not None else _record("prior context")
    r2_bytes = r2_bytes if r2_bytes is not None else r1_bytes
    digest = _sha(r1_bytes)
    layouts = []
    for condition, data in (("R1", r1_bytes), ("R2", r2_bytes)):
        root = tmp_path / condition
        agent = root / "agent"
        builder = root / "builder"
        source_path = (agent if condition == "R1" else builder) / "history" / "C01-H01" / "archive.jsonl"
        source_path.parent.mkdir(parents=True)
        source_path.write_bytes(data)
        builder.mkdir(exist_ok=True)
        source_map = {
            "schema_version": 1,
            "case_id": "C01",
            "t0": "2026-07-21T13:27:30Z",
            "prompt_sha256": "a" * 64,
            "sources": [{
                "artifact_id": "C01-H01",
                "evidence_id": "C01-H01",
                "source_adapter": "codex-jsonl-v1",
                "sha256": digest,
                "condition_relpath": source_path.relative_to(root).as_posix(),
            }],
        }
        (builder / "source-map.json").write_bytes(canonical_json_bytes(source_map))
        layout = ConditionLayout(
            root, condition, agent, builder, root / "service", "b" * 64,
            "c" * 64, "C01", T0, "a" * 64, False,
        )
        layouts.append(seal_layout(layout) if condition == "R1" else layout)
    return tuple(layouts)


def test_corpus_lineage_is_path_independent_and_uses_stable_artifact_ids(tmp_path):
    r1, r2 = _layouts(tmp_path / "first")
    proof, digest = build_corpus_lineage(r1, r2)
    other_r1, other_r2 = _layouts(tmp_path / "second")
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
    r1, r2 = _layouts(tmp_path)
    mutate(r1, r2)

    with pytest.raises(ManifestError):
        build_corpus_lineage(r1, r2)


@pytest.mark.parametrize(
    "record",
    [_record("at t0", "2026-07-21T13:27:30Z"), _record("after", "2026-07-21T13:27:31Z")],
)
def test_corpus_lineage_rejects_t0_or_later_records(tmp_path, record):
    r1, r2 = _layouts(tmp_path, r1_bytes=record, r2_bytes=record)

    with pytest.raises(ManifestError, match="before T0"):
        build_corpus_lineage(r1, r2)


def test_lineage_proof_needs_its_external_digest_and_cannot_leak_paths(tmp_path):
    r1, r2 = _layouts(tmp_path)
    proof, digest = build_corpus_lineage(r1, r2)
    assert "/" not in canonical_json_bytes(proof.canonical()).decode("utf-8")
    assert "uuid" not in canonical_json_bytes(proof.canonical()).decode("utf-8").casefold()

    tampered = replace(proof, corpus_lineage_sha256="b" * 64)
    with pytest.raises(ManifestError, match="external digest"):
        verify_corpus_lineage(tampered, digest)


def test_lineage_rejects_private_identifier_in_a_source_map(tmp_path):
    r1, r2 = _layouts(tmp_path)
    source_map = json.loads((r2.builder_root / "source-map.json").read_bytes())
    source_map["sources"][0]["condition_relpath"] = "builder/history/550e8400-e29b-41d4-a716-446655440000/archive.jsonl"
    (r2.builder_root / "source-map.json").write_bytes(canonical_json_bytes(source_map))

    with pytest.raises(ManifestError, match="private identifier"):
        build_corpus_lineage(r1, r2)
