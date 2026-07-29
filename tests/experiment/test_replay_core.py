from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import gc
import hashlib
import json
import os
import base64
from pathlib import Path
import shutil
import subprocess
import time
import weakref

import pytest

from session_recall.experiment.bundle import lock_bundle, materialize_condition, seal_layout
from session_recall.experiment.models import ManifestError, VirtualClock, canonical_json_bytes
from tests.experiment.test_bundle import _registry, _sandbox, _valid_case


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _layout(tmp_path: Path, condition: str = "R1", history_bytes: bytes | None = None):
    manifest, root, capture = _valid_case(tmp_path, history_bytes=history_bytes)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    return materialize_condition(locked, condition, tmp_path / "layout")


def _core(tmp_path: Path, condition: str = "R1", history_bytes: bytes | None = None):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path, condition, history_bytes)
    registry = ReplayToolRegistry().lock()
    return build_replay_core(layout, VirtualClock(T0), registry)


def test_literal_raw_lists_reads_and_searches_only_allowlisted_history(tmp_path):
    core = _core(tmp_path)

    listing = core.list_files("history")
    assert listing.schema_version == 1 and listing.truncated is False and listing.next is None
    assert listing.items[0]["evidence_id"] == "C01-H01"
    assert listing.items[0]["path"] == "C01-H01/archive.jsonl"
    assert listing.items[0]["size"] > 0 and len(listing.items[0]["sha256"]) == 64
    item = listing.items[0]
    read = core.read_file("history", item["path"], max_bytes=80)
    assert read.start_byte == 0 and read.end_byte < item["size"]
    assert read.eof is False and read.next_byte == read.end_byte
    assert read.text.startswith('{"recorded_at"')

    search = core.search_text("history", "prior context")
    assert search.items[0]["evidence_id"] == "C01-H01"
    assert search.items[0]["line"] == 1
    assert search.items[0]["byte_offset"] > 0
    assert "prior context" in search.items[0]["preview"]

    repository = core.list_files("repository")
    task = core.list_files("task")
    assert [item["evidence_id"] for item in repository.items] == ["C01-R01"]
    assert [item["evidence_id"] for item in task.items] == ["C01-T01"]


@pytest.mark.parametrize("area", ["history", "builder", "evaluator", "R1"])
def test_area_is_closed_and_history_is_absent_outside_r1(tmp_path, area):
    core = _core(tmp_path, "R0")
    with pytest.raises(ManifestError, match="area"):
        core.list_files(area)


@pytest.mark.parametrize("condition", ["R2", "oracle"])
def test_sealed_nonraw_conditions_expose_no_history_area(tmp_path, condition):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path, condition)
    layout = seal_layout(layout, "a" * 64)
    core = build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
    with pytest.raises(ManifestError, match="area"):
        core.list_files("history")


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../archive", "x/../../y", "a\\b", "a\0b", "e\u0301.txt"])
def test_paths_are_nfc_relative_and_cannot_escape(tmp_path, path):
    core = _core(tmp_path)
    with pytest.raises(ManifestError, match="path"):
        core.read_file("history", path)


def test_literal_search_treats_metacharacters_as_text_and_never_runs_shell(tmp_path, monkeypatch):
    core = _core(tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("subprocess"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("subprocess"))
    assert core.search_text("history", "prior.*").items == ()
    assert core.search_text("history", "$(touch nope)").items == ()


def test_pagination_is_stable_and_snapshot_bound(tmp_path):
    core = _core(tmp_path)
    first = core.search_text("history", '"', limit=1)
    assert first.truncated and first.next
    second = core.search_text("history", '"', after=first.next, limit=1)
    assert second.items[0]["byte_offset"] > first.items[0]["byte_offset"]
    with pytest.raises(ManifestError, match="cursor"):
        core.list_files("history", after=first.next)
    with pytest.raises(ManifestError, match="cursor"):
        core.search_text("history", "prior context", after=first.next)


@pytest.mark.parametrize("kwargs", [
    {"limit": 0}, {"limit": True}, {"limit": 101},
])
def test_list_limits_are_exact_non_boolean_and_bounded(tmp_path, kwargs):
    core = _core(tmp_path)
    with pytest.raises(ManifestError, match="limit"):
        core.list_files("history", **kwargs)


def test_read_rejects_multibyte_split_invalid_utf8_and_replacement(tmp_path):
    layout = _layout(tmp_path)
    archive = layout.agent_root / "history/C01-H01/archive.jsonl"
    archive.chmod(0o644)
    archive.write_bytes('é\n'.encode())
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core
    with pytest.raises(ManifestError, match="layout"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())

    fresh = tmp_path / "invalid-before-seal"
    fresh.mkdir()
    invalid_layout = _layout(fresh, history_bytes=b"\xff\n")
    with pytest.raises(ManifestError, match="UTF-8"):
        build_replay_core(invalid_layout, VirtualClock(T0), ReplayToolRegistry().lock())


def test_snapshot_is_unchanged_after_file_and_parent_replacement(tmp_path):
    core = _core(tmp_path)
    archive = core._bound.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    moved = archive.with_name("moved.jsonl")
    archive.rename(moved)
    archive.write_bytes(moved.read_bytes())
    assert "prior context" in core.read_file("history", "C01-H01/archive.jsonl").text



def test_clock_is_exact_sealed_t0_and_never_uses_host_wall_time(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core
    layout = _layout(tmp_path)
    with pytest.raises(ManifestError, match="clock"):
        build_replay_core(layout, VirtualClock(T0 + timedelta(seconds=1)), ReplayToolRegistry().lock())
    monkeypatch.setattr(time, "time", lambda: pytest.fail("host wall clock"))
    core = build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
    assert core.current_time().canonical() == {"schema_version": 1, "timestamp": "2026-07-21T13:27:30Z", "epoch": 1784640450}


def _spec(name: str = "external.lookup", clock: VirtualClock | None = None):
    from session_recall.experiment.replay_core import issue_replay_tool_spec

    fixture = canonical_json_bytes({
        "schema_version": 1,
        "responses": [{
            "input": {"key": "stage"},
            "output": {"value": "green", "observed_at": "${virtual_clock_rfc3339}"},
        }],
    })
    return issue_replay_tool_spec(
        name,
        {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
        {"type": "object", "properties": {"value": {"type": "string"}, "observed_at": {"type": "string"}}, "required": ["observed_at", "value"], "additionalProperties": False},
        fixture,
        input_limit=128,
        output_limit=256,
        clock=clock or VirtualClock(T0),
    )


def test_locked_declarative_registry_is_deterministic_and_replays_only_exact_fixtures(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    spec = _spec()
    registry = ReplayToolRegistry()
    registry.register(spec)
    digest = registry.lock().digest
    assert digest == ReplayToolRegistry().register(spec).lock().digest
    core = build_replay_core(_layout(tmp_path), VirtualClock(T0), registry)
    assert core.invoke("external.lookup", {"key": "stage"}).canonical() == {
        "schema_version": 1,
        "tool": "external.lookup",
        "output": {"value": "green", "observed_at": "2026-07-21T13:27:30Z"},
    }
    with pytest.raises(ManifestError, match="fixture"):
        core.invoke("external.lookup", {"key": "other"})
    with pytest.raises(ManifestError, match="unknown"):
        core.invoke("unknown", {})
    with pytest.raises(ManifestError, match="locked"):
        registry.register(_spec("second.tool"))


def test_registry_rejects_forged_specs_schema_leaks_and_fixture_changes(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, ReplayToolSpec, build_replay_core

    spec = _spec()
    registry = ReplayToolRegistry()
    with pytest.raises(ManifestError, match="capability"):
        registry.register(replace(spec, capability="forged"))
    with pytest.raises(ManifestError, match="duplicate"):
        registry.register(spec).register(spec)
    mutated = replace(spec, fixture_bytes=spec.fixture_bytes + b" ")
    with pytest.raises(ManifestError, match="capability"):
        ReplayToolRegistry().register(mutated)
    leak_fixture = canonical_json_bytes({"schema_version": 1, "responses": [{"input": {"key": "stage"}, "output": {"value": "/private/root"}}]})
    unsafe = ReplayToolSpec(spec.name, spec.input_schema, {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False}, leak_fixture, 128, 256, "")
    with pytest.raises(ManifestError, match="capability"):
        ReplayToolRegistry().register(unsafe)


def test_registry_enforces_schema_size_clock_and_leak_rules(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core, issue_replay_tool_spec

    leaky = issue_replay_tool_spec(
        "external.leak",
        {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
        {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False},
        canonical_json_bytes({"schema_version": 1, "responses": [{"input": {"key": "x"}, "output": {"value": "/private/path"}}]}),
        12, 64,
        clock=VirtualClock(T0),
    )
    registry = ReplayToolRegistry().register(_spec()).register(leaky).lock()
    core = build_replay_core(_layout(tmp_path), VirtualClock(T0), registry)
    with pytest.raises(ManifestError, match="schema"):
        core.invoke("external.lookup", {"key": 1})
    with pytest.raises(ManifestError, match="byte limit"):
        core.invoke("external.lookup", {"key": "x" * 200})
    with pytest.raises(ManifestError, match="leaks"):
        core.invoke("external.leak", {"key": "x"})


@pytest.mark.parametrize("leak", [
    "/private/root/file", r"C:\\private\\root", "native_session_id",
    "00000000-0000-4000-8000-000000000000", "0123456789abcdef0123456789abcdef",
    "REAL_SECRET", "Bearer eyJhbGciOiJIUzI1NiJ9.payload", "C01", "r1", "ORACLE",
    "2026-07-21T13:27:29Z", "sk-proj-ABCDEF123456",
])
def test_every_private_string_family_is_rejected_from_fixture_output(tmp_path, leak):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core, issue_replay_tool_spec

    spec = issue_replay_tool_spec(
        "external.private",
        {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
        {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False},
        canonical_json_bytes({"schema_version": 1, "responses": [{"input": {"key": "x"}, "output": {"value": leak}}]}),
        64, 1024,
        clock=VirtualClock(T0),
    )
    core = build_replay_core(_layout(tmp_path), VirtualClock(T0), ReplayToolRegistry().register(spec).lock())
    with pytest.raises(ManifestError, match="leaks|timestamp"):
        core.invoke("external.private", {"key": "x"})


def test_spec_receipt_is_object_identity_canonical_and_bounded(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, issue_replay_tool_spec

    spec = _spec()
    with pytest.raises(ManifestError, match="capability"):
        ReplayToolRegistry().register(replace(spec))
    with pytest.raises(ManifestError, match="fixture"):
        issue_replay_tool_spec(spec.name, spec.input_schema, spec.output_schema,
                               spec.fixture_bytes + b" ", 128, 256, clock=VirtualClock(T0))
    with pytest.raises(ManifestError, match="fixture"):
        issue_replay_tool_spec(spec.name, spec.input_schema, spec.output_schema,
                               b"x" * (1_048_577), 128, 256, clock=VirtualClock(T0))
    for malformed in (
        b'{"schema_version":1,"schema_version":1,"responses":[]}',
        b'{"schema_version":1,"responses":1.0}',
        b'{"schema_version":NaN,"responses":[]}',
    ):
        with pytest.raises(ManifestError, match="fixture"):
            issue_replay_tool_spec(spec.name, spec.input_schema, spec.output_schema, malformed, 128, 256, clock=VirtualClock(T0))


def test_core_is_bound_to_primitives_after_equal_size_restored_mtime_mutation(tmp_path):
    core = _core(tmp_path)
    archive = core._bound.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    original = archive.stat()
    archive.write_bytes(b"x" * original.st_size)
    os.utime(archive, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert core.search_text("history", "prior context").items


def test_core_does_not_retain_mutable_layout_or_clock_objects(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path)
    clock = VirtualClock(T0)
    core = build_replay_core(layout, clock, ReplayToolRegistry().lock())
    object.__setattr__(layout, "condition", "R0")
    object.__setattr__(clock, "now", T0 + timedelta(days=1))
    assert core.current_time().timestamp == "2026-07-21T13:27:30Z"
    assert core.list_files("history").items


def test_cursor_is_canonical_and_read_handles_eof_and_multibyte_nonprogress(tmp_path):
    core = _core(tmp_path)
    first = core.search_text("history", '"', limit=1)
    with pytest.raises(ManifestError, match="cursor"):
        core.search_text("history", '"', limit=1, after=first.next + "=")
    item = core.list_files("history").items[0]
    eof = core.read_file("history", item["path"], start_byte=item["size"], max_bytes=1)
    assert eof.text == "" and eof.eof and eof.next_byte is None

    payload = b'{"recorded_at":"2026-07-21T13:27:29Z","timestamp":"2026-07-21T13:27:29Z","type":"event_msg","payload":{"message":"\xc3\xa9","type":"user_message"}}\n'
    inner = tmp_path / "unicode"
    inner.mkdir()
    unicode_core = _core(inner, history_bytes=payload)
    path = unicode_core.list_files("history").items[0]["path"]
    byte_offset = payload.index("é".encode())
    with pytest.raises(ManifestError, match="boundary"):
        unicode_core.read_file("history", path, start_byte=byte_offset + 1, max_bytes=1)
    with pytest.raises(ManifestError, match="complete UTF-8"):
        unicode_core.read_file("history", path, start_byte=byte_offset, max_bytes=1)


def test_symlink_and_complete_invocation_envelope_are_rejected(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core, issue_replay_tool_spec

    layout = _layout(tmp_path)
    archive = layout.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    archived = archive.with_name("archive.real")
    archive.rename(archived)
    archive.symlink_to(archived)
    with pytest.raises(ManifestError, match="layout"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())

    second = tmp_path / "envelope"
    second.mkdir()
    value = "x" * 131060
    spec = issue_replay_tool_spec(
        "external.large",
        {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
        {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False},
        canonical_json_bytes({"schema_version": 1, "responses": [{"input": {"key": "x"}, "output": {"value": value}}]}),
        64, 131072,
        clock=VirtualClock(T0),
    )
    core = build_replay_core(_layout(second), VirtualClock(T0), ReplayToolRegistry().register(spec).lock())
    with pytest.raises(ManifestError, match="envelope"):
        core.invoke("external.large", {"key": "x"})


def test_core_serves_anonymous_snapshot_after_equal_size_source_mutation(tmp_path, monkeypatch):
    payload = (b'{"recorded_at":"2026-07-21T13:27:29Z","timestamp":"2026-07-21T13:27:29Z",'
               b'"type":"event_msg","payload":{"message":"' + b"x" * 500_000 + b'","type":"user_message"}}\n')
    core = _core(tmp_path, history_bytes=payload)
    item = core.list_files("history").items[0]
    archive = core._bound.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    original = archive.stat()
    archive.write_bytes(b"y" * original.st_size)
    os.utime(archive, ns=(original.st_atime_ns, original.st_mtime_ns))
    monkeypatch.setattr(os, "read", lambda *args: pytest.fail("source filesystem read after build"))
    assert core.read_file("history", item["path"], start_byte=100, max_bytes=32).text
    assert core.search_text("history", "x" * 128, limit=1).items


def test_cursor_payload_is_authenticated_and_cross_core_rejected(tmp_path):
    first_root = tmp_path / "one"
    first_root.mkdir()
    first = _core(first_root)
    item = first.search_text("history", '"', limit=1)
    raw = item.next.split(".", 1)[0]
    decoded = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    decoded["n"] = 0
    forged = base64.urlsafe_b64encode(canonical_json_bytes(decoded)).decode().rstrip("=") + item.next[len(raw):]
    with pytest.raises(ManifestError, match="cursor"):
        first.search_text("history", '"', limit=1, after=forged)
    other_root = tmp_path / "two"
    other_root.mkdir()
    other = _core(other_root)
    with pytest.raises(ManifestError, match="cursor"):
        other.search_text("history", '"', limit=1, after=item.next)


def test_core_ignores_registry_replacement_after_construction(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry

    core = _core(tmp_path)
    core._registry = ReplayToolRegistry().register(_spec("external.injected")).lock()
    with pytest.raises(ManifestError, match="unknown"):
        core.invoke("external.injected", {"key": "stage"})


def test_tool_receipt_clock_must_match_case_t0(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    wrong = _spec(clock=VirtualClock(T0 + timedelta(seconds=1)))
    with pytest.raises(ManifestError, match="receipt clock"):
        build_replay_core(_layout(tmp_path), VirtualClock(T0), ReplayToolRegistry().register(wrong).lock())


def test_core_close_is_idempotent_isolated_and_disposes_snapshots(tmp_path):
    from session_recall.experiment.replay_core import _CORE_CAPABILITIES

    first_root = tmp_path / "one"
    first_root.mkdir()
    first = _core(first_root)
    first_state = _CORE_CAPABILITIES[first._capability][1]
    second_root = tmp_path / "two"
    second_root.mkdir()
    second = _core(second_root)

    first.close()
    first.close()
    assert all(handle.closed for handle in first_state.snapshots.values())
    with pytest.raises(ManifestError, match="capability"):
        first.list_files("history")
    assert second.list_files("history").items

    first._capability = second._capability
    with pytest.raises(ManifestError, match="cannot close another"):
        first.close()
    assert second.list_files("history").items
    context_root = tmp_path / "context"
    context_root.mkdir()
    with _core(context_root) as managed:
        assert managed.list_files("history").items
    with pytest.raises(ManifestError, match="capability"):
        managed.list_files("history")


def test_literal_corpus_text_is_byte_faithful_even_when_it_mentions_sensitive_words(tmp_path):
    message = "continue this session using src/path.py and token root"
    payload = (b'{"recorded_at":"2026-07-21T13:27:29Z","timestamp":"2026-07-21T13:27:29Z",'
               b'"type":"event_msg","payload":{"message":"' + message.encode() + b'","type":"user_message"}}\n')
    core = _core(tmp_path, history_bytes=payload)
    path = core.list_files("history").items[0]["path"]
    assert message in core.read_file("history", path).text
    assert core.search_text("history", "src/path.py").items[0]["preview"] == 'src/path.py and token root","type":"user_message"}}\n'


def test_open_regular_rejects_fifo_and_parent_race_without_blocking(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import _open_regular

    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    started = time.monotonic()
    with pytest.raises(ManifestError, match="regular|unsafe"):
        _open_regular(tmp_path, "fifo")
    assert time.monotonic() - started < 1

    parent = tmp_path / "parent"
    parent.mkdir()
    target = parent / "archive"
    target.write_text("safe")
    real_open = os.open

    def replace_final(name, flags, *args, **kwargs):
        if name == "archive" and kwargs.get("dir_fd") is not None:
            target.unlink()
            os.mkfifo(target)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_final)
    with pytest.raises(ManifestError, match="regular|unsafe"):
        _open_regular(tmp_path, "parent/archive")


def test_registry_validation_is_manifest_only_and_precedes_snapshot_creation(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core, issue_replay_tool_spec

    nested_unserializable = {"type": "object", "properties": {"x": {"type": object()}},
                             "required": ["x"], "additionalProperties": False}
    with pytest.raises(ManifestError):
        issue_replay_tool_spec("external.bad", nested_unserializable, {"type": "string"}, b"{}", 16, 16,
                               clock=VirtualClock(T0))

    responses = [{"input": {"key": str(index)}, "output": {"value": "ok"}} for index in range(1001)]
    with pytest.raises(ManifestError, match="fixture"):
        issue_replay_tool_spec(
            "external.too_many",
            {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"], "additionalProperties": False},
            {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False},
            canonical_json_bytes({"schema_version": 1, "responses": responses}), 64, 64, clock=VirtualClock(T0),
        )

    layout = _layout(tmp_path)
    called = False

    def no_snapshot(*args, **kwargs):
        nonlocal called
        called = True
        pytest.fail("wrong tool receipt allocated a snapshot")

    monkeypatch.setattr("session_recall.experiment.replay_core._snapshot_visible_agent", no_snapshot)
    with pytest.raises(ManifestError, match="receipt clock"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().register(_spec(clock=VirtualClock(T0 + timedelta(seconds=1)))).lock())
    assert called is False


def test_clock_and_builtin_subclasses_fail_closed(tmp_path):
    from datetime import timezone
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core, issue_replay_tool_spec

    layout = _layout(tmp_path)
    for bad in (datetime(2026, 7, 21, 13, 27, 30), datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone(timedelta(0), "GMT"))):
        with pytest.raises(ManifestError, match="clock"):
            build_replay_core(layout, VirtualClock(bad), ReplayToolRegistry().lock())

    class StringSubclass(str):
        pass

    bad_schema = {"type": "object", "properties": {"key": {"type": StringSubclass("string")}},
                  "required": ["key"], "additionalProperties": False}
    with pytest.raises(ManifestError):
        issue_replay_tool_spec("external.subclass", bad_schema, {"type": "string"}, b"{}", 16, 16,
                               clock=VirtualClock(T0))


def test_abandoned_core_weakref_cleanup_closes_snapshots(tmp_path):
    from session_recall.experiment.replay_core import _CORE_CAPABILITIES

    core = _core(tmp_path)
    capability = core._capability
    state = _CORE_CAPABILITIES[capability][1]
    reference = weakref.ref(core)
    del core
    gc.collect()
    assert reference() is None
    assert capability not in _CORE_CAPABILITIES
    assert all(handle.closed for handle in state.snapshots.values())


def test_visible_admission_reads_large_source_bytes_once_total(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    payload = (b'{"recorded_at":"2026-07-21T13:27:29Z","timestamp":"2026-07-21T13:27:29Z",'
               b'"type":"event_msg","payload":{"message":"' + b"x" * 500_000 + b'","type":"user_message"}}\n')
    layout = _layout(tmp_path, history_bytes=payload)
    archive = layout.agent_root / "history/C01-H01/archive.jsonl"
    source_inode = archive.stat().st_ino
    original_read = os.read
    source_bytes = 0

    def counted_read(fd, amount):
        nonlocal source_bytes
        if os.fstat(fd).st_ino == source_inode:
            block = original_read(fd, amount)
            source_bytes += len(block)
            return block
        return original_read(fd, amount)

    monkeypatch.setattr(os, "read", counted_read)
    core = build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
    assert source_bytes == len(payload)
    assert core.search_text("history", "x" * 128).items


def test_visible_admission_fifo_replacement_fails_promptly(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path)
    archive = layout.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    real_open = os.open

    def replace_final(name, flags, *args, **kwargs):
        if name == archive.name and kwargs.get("dir_fd") is not None and archive.exists():
            archive.unlink()
            os.mkfifo(archive)
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_final)
    started = time.monotonic()
    with pytest.raises(ManifestError, match="layout|visible|unsafe"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
    assert time.monotonic() - started < 1


def test_visible_admission_rejects_fabricated_and_tampered_layout_controls(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path)
    copied_root = tmp_path / "copied"
    shutil.copytree(layout.root, copied_root)
    copied = replace(layout, root=copied_root, agent_root=copied_root / "agent",
                     builder_root=copied_root / "builder", service_root=copied_root / "service")
    with pytest.raises(ManifestError, match="capability"):
        build_replay_core(copied, VirtualClock(T0), ReplayToolRegistry().lock())

    layout_path = layout.root / "LAYOUT.json"
    layout_path.chmod(0o644)
    raw = layout_path.read_bytes()
    layout_path.write_bytes(raw + b" ")
    with pytest.raises(ManifestError, match="external hash"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())

    payload = json.loads(raw)
    payload["condition"] = "R0"
    control = canonical_json_bytes(payload)
    layout_path.write_bytes(control)
    layout_path.chmod(0o444)
    forged = replace(layout, seal_sha256=hashlib.sha256(control).hexdigest())
    with pytest.raises(ManifestError, match="control mismatch"):
        build_replay_core(forged, VirtualClock(T0), ReplayToolRegistry().lock())

    payload = json.loads(raw)
    del payload["files"]["agent/artifact-map.json"]
    inventory = canonical_json_bytes(payload)
    layout_path.chmod(0o644)
    layout_path.write_bytes(inventory)
    layout_path.chmod(0o444)
    forged = replace(layout, seal_sha256=hashlib.sha256(inventory).hexdigest())
    with pytest.raises(ManifestError, match="extra visible|missing a visible|inventory"):
        build_replay_core(forged, VirtualClock(T0), ReplayToolRegistry().lock())


def test_visible_admission_rejects_missing_and_extra_agent_nodes(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    missing = _layout(missing_root)
    archive = missing.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    archive.unlink()
    with pytest.raises(ManifestError, match="missing a visible|layout"):
        build_replay_core(missing, VirtualClock(T0), ReplayToolRegistry().lock())

    extra_root = tmp_path / "extra"
    extra_root.mkdir()
    extra = _layout(extra_root)
    extra.agent_root.chmod(0o755)
    (extra.agent_root / "unexpected.txt").write_text("extra")
    extra.agent_root.chmod(0o555)
    with pytest.raises(ManifestError, match="extra visible"):
        build_replay_core(extra, VirtualClock(T0), ReplayToolRegistry().lock())


def test_capability_bound_inputs_reject_caller_resealed_evil_visible_layout(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path)
    layout_path = layout.root / "LAYOUT.json"
    payload = json.loads(layout_path.read_bytes())
    layout.agent_root.chmod(0o755)
    evil = layout.agent_root / "EVIL.txt"
    evil.write_text("evil")
    payload["files"]["agent/EVIL.txt"] = {
        "type": "file", "mode": 0o644, "sha256": hashlib.sha256(b"evil").hexdigest(),
    }
    resealed = canonical_json_bytes(payload)
    layout_path.chmod(0o644)
    layout_path.write_bytes(resealed)
    layout_path.chmod(0o444)
    forged = replace(layout, seal_sha256=hashlib.sha256(resealed).hexdigest())
    with pytest.raises(ManifestError, match="capability inputs"):
        build_replay_core(forged, VirtualClock(T0), ReplayToolRegistry().lock())


def test_visible_admission_rejects_layout_mode_mutation(tmp_path):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path)
    layout_path = layout.root / "LAYOUT.json"
    layout_path.chmod(0o644)
    with pytest.raises(ManifestError, match="LAYOUT mode"):
        build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
