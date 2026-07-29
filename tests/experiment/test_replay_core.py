from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import time

import pytest

from session_recall.experiment.bundle import lock_bundle, materialize_condition
from session_recall.experiment.models import ManifestError, VirtualClock, canonical_json_bytes
from tests.experiment.test_bundle import _registry, _sandbox, _valid_case


T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=UTC)


def _layout(tmp_path: Path, condition: str = "R1"):
    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    return materialize_condition(locked, condition, tmp_path / "layout")


def _core(tmp_path: Path, condition: str = "R1"):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core

    layout = _layout(tmp_path, condition)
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


@pytest.mark.parametrize("area", ["history", "builder", "evaluator", "R1"])
def test_area_is_closed_and_history_is_absent_outside_r1(tmp_path, area):
    core = _core(tmp_path, "R0")
    with pytest.raises(ManifestError, match="area"):
        core.list_files(area)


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


def test_snapshot_rejects_file_and_parent_replacement_after_core_build(tmp_path):
    core = _core(tmp_path)
    archive = core._layout.agent_root / "history/C01-H01/archive.jsonl"
    archive.parent.chmod(0o755)
    archive.chmod(0o644)
    moved = archive.with_name("moved.jsonl")
    archive.rename(moved)
    archive.write_bytes(moved.read_bytes())
    with pytest.raises(ManifestError, match="changed or was replaced"):
        core.read_file("history", "C01-H01/archive.jsonl")



def test_clock_is_exact_sealed_t0_and_never_uses_host_wall_time(tmp_path, monkeypatch):
    from session_recall.experiment.replay_core import ReplayToolRegistry, build_replay_core
    layout = _layout(tmp_path)
    with pytest.raises(ManifestError, match="clock"):
        build_replay_core(layout, VirtualClock(T0 + timedelta(seconds=1)), ReplayToolRegistry().lock())
    monkeypatch.setattr(time, "time", lambda: pytest.fail("host wall clock"))
    core = build_replay_core(layout, VirtualClock(T0), ReplayToolRegistry().lock())
    assert core.current_time().canonical() == {"schema_version": 1, "timestamp": "2026-07-21T13:27:30Z", "epoch": 1784640450}


def _spec(name: str = "external.lookup"):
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
    )
    registry = ReplayToolRegistry().register(_spec()).register(leaky).lock()
    core = build_replay_core(_layout(tmp_path), VirtualClock(T0), registry)
    with pytest.raises(ManifestError, match="schema"):
        core.invoke("external.lookup", {"key": 1})
    with pytest.raises(ManifestError, match="byte limit"):
        core.invoke("external.lookup", {"key": "x" * 200})
    with pytest.raises(ManifestError, match="leaks"):
        core.invoke("external.leak", {"key": "x"})
