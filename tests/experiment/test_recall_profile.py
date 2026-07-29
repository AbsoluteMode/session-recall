from __future__ import annotations

from dataclasses import replace
import hashlib
import os
from pathlib import Path
from datetime import UTC, datetime

import pytest

from session_recall.embed import FakeEmbedder
from session_recall.experiment.bundle import lock_bundle, materialize_condition, verify_layout_hash
from session_recall.experiment.lineage import build_corpus_lineage, verify_corpus_lineage
from session_recall.experiment.models import ManifestError, canonical_json_bytes
from session_recall.experiment.recall_profile import (
    NONE_RERANKER,
    EmbeddingFingerprint,
    ExperimentBuildStore,
    EmbeddingPreflight,
    RecallProfileSettings,
    build_frozen_profile,
    open_query_only_profile,
    preflight_embedding_backend,
    register_in_process_embedding_backend,
    seal_profile,
    verify_profile_hash,
)
from session_recall.retrieve import Recall
from tests.experiment.test_bundle import _registry, _sandbox, _valid_case


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class _Embedder(FakeEmbedder):
    def __init__(self, dimension: int = 2):
        super().__init__(dimension)
        self.fingerprint = EmbeddingFingerprint(
            "in-process-test-v1", _sha(b"model"), dimension, _sha(b"document"),
            _sha(b"query"), "unit-v1",
        )


class _Reranker:
    fingerprint = NONE_RERANKER


TEST_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _settings(embedder, **kwargs):
    return RecallProfileSettings(git_commit=TEST_COMMIT,
                                 embedding_preflight=register_in_process_embedding_backend(embedder),
                                 **kwargs)


def _r2(tmp_path: Path):
    root = tmp_path / "input"
    root.mkdir(parents=True)
    manifest, case_root, capture_root = _valid_case(root)
    locked = lock_bundle(case_root, manifest, capture_root, _registry(root), _sandbox(), root / "locked")
    r1 = materialize_condition(locked, "R1", tmp_path / "R1")
    r2 = materialize_condition(locked, "R2", tmp_path / "R2")
    proof, digest = build_corpus_lineage(r1, r2)
    return r2, verify_corpus_lineage(proof, digest)


def test_fingerprints_and_build_store_reject_noncanonical_or_invalid_vectors(tmp_path):
    with pytest.raises(ManifestError):
        EmbeddingFingerprint("test", "not-a-hash", 2, _sha(b"d"), _sha(b"q"), "v1")
    with pytest.raises(ManifestError):
        EmbeddingFingerprint("test", _sha(b"m"), 0, _sha(b"d"), _sha(b"q"), "v1")
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    store = ExperimentBuildStore(db_dir / "profile.db", 2, _sha(b"fingerprint"))
    try:
        from session_recall.models import Chunk
        chunk = Chunk("s", "u", "user", "text", "p", "", "", 1, "x", 0, 1, 0, _sha(b"text"), "claude")
        for vector in ([1.0], [1.0, 2.0, 3.0], [float("nan"), 0.0], [float("inf"), 0.0]):
            with pytest.raises(ManifestError):
                store.add(chunk, vector)
    finally:
        store.close()


def test_r2_profile_is_self_contained_then_sealed_query_only(tmp_path):
    r2, lineage = _r2(tmp_path)
    seen = []

    def indexer(store, embedder, roots):
        seen.append(roots)
        assert all("builder" not in str(path) for path in (roots.codex_dirs + ((roots.claude_projects,) if roots.claude_projects else ())) )
        from session_recall.experiment.recall_profile import production_index_adapter
        return production_index_adapter(store, embedder, roots)

    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage, indexer=indexer)
    assert seen and not built.sealed
    assert built.service_root.is_dir()
    assert (built.service_root / "LINEAGE.json").is_file()
    assert all(not str(value).startswith("/") for value in built.metadata.values() if isinstance(value, str))
    with pytest.raises(ManifestError):
        open_query_only_profile(built, _Embedder())
    frozen, sealed_layout = seal_profile(built)
    assert frozen.sealed and verify_profile_hash(frozen) and verify_layout_hash(sealed_layout)
    moved = r2.builder_root.with_name("builder-gone")
    os.chmod(r2.root, 0o755)  # model the evaluator retiring private builder storage
    r2.builder_root.rename(moved)
    query = open_query_only_profile(frozen, _Embedder())
    try:
        assert query.db.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(Exception):
            query.db.execute("CREATE TABLE forbidden(x)")
        with pytest.raises(RuntimeError):
            query.commit()
    finally:
        query.close()


def test_complete_codex_lineage_keeps_metadata_sealed_and_fractional_turns_navigable():
    """Native Codex envelopes are complete lineage, not forced fake turns."""
    from session_recall.experiment.recall_profile import _sealed_native_events

    t0 = datetime(2026, 7, 21, 13, 27, 30, 291000, tzinfo=UTC)
    rows = [
        {"timestamp": "2026-07-21T13:27:30.000Z", "type": "session_meta", "payload": {"id": "codex-session"}},
        {"timestamp": "2026-07-21T13:27:30.001Z", "type": "turn_context", "payload": {"turn_id": "t1"}},
        {"timestamp": "2026-07-21T13:27:30.002Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
        {"timestamp": "2026-07-21T13:27:30.003Z", "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 7}}}},
        {"timestamp": "2026-07-21T13:27:30.100Z", "type": "event_msg", "payload": {"type": "user_message", "message": "exact pre-T0 content"}},
    ]
    raw = b"".join(canonical_json_bytes(row) + b"\n" for row in rows)
    events = _sealed_native_events(raw, "codex", t0)
    assert [item["navigable"] for item in events] == [False, False, False, False, True]
    assert events[-1]["occurred_at"] == "2026-07-21T13:27:30.100000Z"
    assert events[-1]["content"] == "exact pre-T0 content"


def test_build_rejects_wrong_condition_or_lineage_and_oracle_never_calls_indexer(tmp_path):
    r2, lineage = _r2(tmp_path / "first")
    with pytest.raises(ManifestError):
        wrong_embedder = _Embedder()
        build_frozen_profile(replace(r2, condition="R1"), _settings(wrong_embedder), wrong_embedder, _Reranker(), lineage)
    with pytest.raises(ManifestError):
        bad_embedder = _Embedder()
        build_frozen_profile(r2, _settings(bad_embedder), bad_embedder, _Reranker(), replace(lineage, corpus_lineage_sha256="0" * 64))

    root = tmp_path / "oracle"
    root.mkdir()
    manifest, case_root, capture_root = _valid_case(root)
    locked = lock_bundle(case_root, manifest, capture_root, _registry(root), _sandbox(), root / "locked")
    oracle = materialize_condition(locked, "oracle", tmp_path / "oracle-layout")
    built = build_frozen_profile(oracle, RecallProfileSettings(TEST_COMMIT), None, None, None,
                                 indexer=lambda *_: (_ for _ in ()).throw(AssertionError("must not index oracle")))
    assert built.oracle_corpus_sha256 and built.corpus_lineage_sha256 is None and built.vector_dimension is None


def test_profile_and_layout_external_seals_detect_bytes_and_modes(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    frozen, layout = seal_profile(built)
    membership = frozen.service_root / "MEMBERSHIP.json"
    membership.chmod(0o644)
    membership.write_bytes(membership.read_bytes() + b" ")
    assert not verify_profile_hash(frozen)
    assert not verify_layout_hash(layout)


@pytest.mark.parametrize("target", ["db", "corpus", "membership", "profile"])
def test_frozen_profile_rejects_each_control_member_mode_mutation(tmp_path, target):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage))
    path = {"db": frozen.db_path, "membership": frozen.service_root / "MEMBERSHIP.json",
            "profile": frozen.service_root / "PROFILE.json",
            "corpus": next(frozen.service_root.glob("corpus/codex-sessions/*/session.jsonl"))}[target]
    path.chmod(0o600)
    assert not verify_profile_hash(frozen)


def test_frozen_profile_rejects_profile_control_bytes(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage))
    control = frozen.service_root / "PROFILE.json"
    control.chmod(0o600)
    control.write_bytes(control.read_bytes() + b" ")
    assert not verify_profile_hash(frozen)


def test_external_db_and_forged_profile_settings_cannot_be_verified_or_served(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage))
    outside = tmp_path / "outside.db"
    outside.write_bytes(frozen.db_path.read_bytes())
    for forged in (replace(frozen, db_path=outside),
                   replace(frozen, settings=RecallProfileSettings(TEST_COMMIT, query_limit=1))):
        assert not verify_profile_hash(forged)
        with pytest.raises(ManifestError):
            open_query_only_profile(forged, _Embedder())


def test_frozen_query_store_runs_real_recall_after_builder_retirement(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage))
    os.chmod(r2.root, 0o755)
    r2.builder_root.rename(r2.builder_root.with_name("retired-builder"))
    store = open_query_only_profile(frozen, _Embedder())
    try:
        recall = Recall(store, _Embedder())
        hits = recall.recall_search("prior context")
        assert hits
        assert recall.expand_around(hits[0].session_id, hits[0].uuid, source=hits[0].source)
        assert recall.step(hits[0].session_id, hits[0].uuid, "next", source=hits[0].source) == []
        assert recall.grep("prior context")
    finally:
        store.close()


def test_seal_rejects_service_corpus_replacement_after_build(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    source = next(built.service_root.glob("corpus/codex-sessions/*/session.jsonl"))
    source.write_bytes(source.read_bytes().replace(b"prior context", b"forged context"))
    with pytest.raises(ManifestError, match="changed after the verified build"):
        seal_profile(built)


def test_seal_rejects_extra_membership_entry(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    membership = built.service_root / "MEMBERSHIP.json"
    import json
    payload = json.loads(membership.read_text())
    payload["chunks"].append({"chunk_id": 999, "content_sha256": _sha(b"bogus"),
                              "evidence_id": "C01-H01", "cursor": "C01-R000001",
                              "source_record_sha256": [_sha(b"bogus-record")]})
    membership.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    with pytest.raises(ManifestError):
        seal_profile(built)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_seal_rejects_nonfinite_post_index_vector(tmp_path, value):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    from session_recall.store import sqlite3
    import sqlite_vec
    db = sqlite3.connect(str(built.db_path))
    try:
        db.enable_load_extension(True); sqlite_vec.load(db); db.enable_load_extension(False)
        db.execute("UPDATE vec_chunks SET embedding = ? WHERE chunk_id = 1",
                   (sqlite_vec.serialize_float32([value, 0.0]),))
        db.commit()
    finally:
        db.close()
    with pytest.raises(ManifestError):
        seal_profile(built)


def test_seal_rejects_post_index_schema_mutation(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    from session_recall.store import sqlite3
    db = sqlite3.connect(str(built.db_path))
    try:
        db.execute("CREATE TABLE forged_schema(x TEXT)")
        db.commit()
    finally:
        db.close()
    with pytest.raises(ManifestError):
        seal_profile(built)


def test_embedding_preflight_is_cache_only_and_loopback_pinned(tmp_path):
    embedder = _Embedder()
    r2, lineage = _r2(tmp_path / "build")
    production = _Embedder()
    production.fingerprint = EmbeddingFingerprint("phase-b-loopback-v1", production.fingerprint.model_digest,
                                                  2, production.fingerprint.document_parameters_sha256,
                                                  production.fingerprint.query_parameters_sha256, "v1")
    production.base_url = "http://127.0.0.1:11434"
    marker = tmp_path / "cached-model.bin"
    marker.write_bytes(b"model")
    with pytest.raises(ManifestError, match="preflight"):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT), production, _Reranker(), lineage)
    receipt = preflight_embedding_backend(production, marker)
    assert receipt.capability
    marker.write_bytes(b"mutated")
    with pytest.raises(ManifestError, match="changed after registration"):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=receipt), production, _Reranker(), lineage)
    marker.write_bytes(b"model")
    production.base_url = "http://127.0.0.1:9999"
    with pytest.raises(ManifestError, match="changed after registration"):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=receipt), production, _Reranker(), lineage)
    with pytest.raises(ManifestError):
        preflight_embedding_backend(_Embedder(), marker)  # endpoint is read from the object
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=receipt), _Embedder(), _Reranker(), lineage)


def test_preflight_receipts_bind_object_identity_and_socketless_endpoint(tmp_path):
    r2, lineage = _r2(tmp_path)
    registered = _Embedder()
    receipt = register_in_process_embedding_backend(registered)

    class EqualButDistinct(_Embedder):
        def __eq__(self, other):
            return True

    distinct = EqualButDistinct()
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=receipt), distinct, _Reranker(), lineage)
    registered.endpoint = "http://127.0.0.1:11434"
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=receipt), registered, _Reranker(), lineage)
    forged = replace(receipt, backend_identity=id(distinct))
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=forged), registered, _Reranker(), lineage)
    forged_fp = replace(receipt, fingerprint_digest=_sha(b"forged"))
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT, embedding_preflight=forged_fp), registered, _Reranker(), lineage)


def test_identical_profiles_have_path_independent_db_hashes(tmp_path):
    left, left_lineage = _r2(tmp_path / "left")
    right, right_lineage = _r2(tmp_path / "right")
    left_embedder = _Embedder()
    right_embedder = _Embedder()
    left_profile = build_frozen_profile(left, _settings(left_embedder), left_embedder, _Reranker(), left_lineage)
    right_profile = build_frozen_profile(right, _settings(right_embedder), right_embedder, _Reranker(), right_lineage)
    assert left_profile.index_sha256 == right_profile.index_sha256
    assert left_profile.membership_sha256 == right_profile.membership_sha256


def test_identical_oracle_profiles_have_path_independent_hashes(tmp_path):
    def oracle_layout(root):
        root.mkdir(parents=True)
        manifest, case_root, capture_root = _valid_case(root)
        locked = lock_bundle(case_root, manifest, capture_root, _registry(root), _sandbox(), root / "locked")
        return materialize_condition(locked, "oracle", root / "layout")
    left = build_frozen_profile(oracle_layout(tmp_path / "left"), RecallProfileSettings(TEST_COMMIT), None, None, None)
    right = build_frozen_profile(oracle_layout(tmp_path / "right"), RecallProfileSettings(TEST_COMMIT), None, None, None)
    assert left.oracle_corpus_sha256 == right.oracle_corpus_sha256
    assert left.index_sha256 == right.index_sha256


def test_malformed_nested_profile_and_query_backend_fail_closed(tmp_path):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    frozen, _ = seal_profile(build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage))
    object.__setattr__(frozen, "settings", "not-settings")
    assert not verify_profile_hash(frozen)
    with pytest.raises(ManifestError):
        open_query_only_profile(frozen, "not-an-embedder")


@pytest.mark.parametrize("value", [object(), "bad", 1])
def test_build_normalizes_malformed_r2_inputs_to_manifest_error(tmp_path, value):
    r2, lineage = _r2(tmp_path)
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, RecallProfileSettings(TEST_COMMIT), value, value, lineage)


@pytest.mark.parametrize("lineage", [object(), "bad", 1])
def test_build_normalizes_malformed_lineage_to_manifest_error(tmp_path, lineage):
    r2, _ = _r2(tmp_path)
    embedder = _Embedder()
    with pytest.raises(ManifestError):
        build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)


@pytest.mark.parametrize("mutation", ["membership", "auxiliary", "database", "corpus", "mode", "vec_orphan", "fts_orphan"])
def test_seal_rejects_every_profile_member_mutation(tmp_path, mutation):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    if mutation == "membership":
        (built.service_root / "MEMBERSHIP.json").unlink()
    elif mutation == "auxiliary":
        (built.db_path.parent / (built.db_path.name + "-wal")).write_bytes(b"x")
    elif mutation == "database":
        with built.db_path.open("r+b") as handle:
            handle.seek(100)
            handle.write(b"x")
    elif mutation == "corpus":
        path = next(built.service_root.glob("corpus/codex-sessions/*/session.jsonl"))
        path.write_bytes(path.read_bytes() + b"\n")
    elif mutation == "mode":
        (built.service_root / "MEMBERSHIP.json").chmod(0o600)
    else:
        from session_recall.store import sqlite3
        import sqlite_vec
        db = sqlite3.connect(str(built.db_path))
        try:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            db.enable_load_extension(False)
            table = "vec_chunks" if mutation == "vec_orphan" else "fts_chunks"
            db.execute(f"DELETE FROM {table}")
            db.commit()
        finally:
            db.close()
    with pytest.raises((ManifestError, OSError, ValueError)):
        seal_profile(built)


@pytest.mark.parametrize("table", ["vec_chunks", "fts_chunks"])
def test_seal_rejects_orphan_index_rows(tmp_path, table):
    r2, lineage = _r2(tmp_path)
    embedder = _Embedder()
    built = build_frozen_profile(r2, _settings(embedder), embedder, _Reranker(), lineage)
    from session_recall.store import sqlite3
    import sqlite_vec
    db = sqlite3.connect(str(built.db_path))
    try:
        db.enable_load_extension(True); sqlite_vec.load(db); db.enable_load_extension(False)
        if table == "vec_chunks":
            db.execute("INSERT INTO vec_chunks(chunk_id, embedding) VALUES (?, ?)",
                       (999, sqlite_vec.serialize_float32([0.0, 0.0])))
        else:
            db.execute("INSERT INTO fts_chunks(text, chunk_id) VALUES (?, ?)", ("orphan", 999))
        db.commit()
    finally:
        db.close()
    with pytest.raises(ManifestError):
        seal_profile(built)


def test_rejects_unsafe_public_fingerprint_and_commit_fields():
    with pytest.raises(ManifestError):
        EmbeddingFingerprint("/private/backend", _sha(b"m"), 2, _sha(b"d"), _sha(b"q"), "v1")
    with pytest.raises(ManifestError):
        RecallProfileSettings(git_commit="not-a-git-sha")
    with pytest.raises(ManifestError):
        RecallProfileSettings(git_commit="0" * 40)
