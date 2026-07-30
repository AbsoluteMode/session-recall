from __future__ import annotations
import json
from pathlib import Path
import pytest
from session_recall.experiment.runner import (
    RunnerConfig, RunSpec, build_exploration_command, build_report_command,
    build_report_envelope, count_visible_tokens,
)


@pytest.fixture
def run_spec(tmp_path):
    """Use Task4C's genuine sealed layout and live capability-issued handle."""
    from session_recall.experiment.bundle import lock_bundle, materialize_condition
    from session_recall.experiment.models import VirtualClock
    from session_recall.experiment.replay_core import ReplayToolRegistry
    from session_recall.experiment.replay_tools import ReplayTraceSink, start_replay_service
    from tests.experiment.test_bundle import _registry, _sandbox, _valid_case
    from tests.experiment.test_replay_tools import _transport_receipt
    manifest, root, capture = _valid_case(tmp_path)
    locked = lock_bundle(root, manifest, capture, _registry(tmp_path), _sandbox(), tmp_path / "locked")
    layout = materialize_condition(locked, "R0", tmp_path / "layout")
    registry = ReplayToolRegistry().lock()
    sink = ReplayTraceSink(tmp_path / "evaluator" / "trace.bin", forbidden_roots=(layout.root,))
    service = start_replay_service(layout, None, VirtualClock(layout.t0), None, None, registry, sink,
        transport_receipt=_transport_receipt(registry, layout, sink, clock=VirtualClock(layout.t0)))
    spec = RunSpec(layout, None, service, RunnerConfig("gpt-5.6-terra", "medium", 2, "terra-pinned", "a" * 64),
        tmp_path / "results", tmp_path / "private", locked.root, tmp_path / "source", tmp_path / "evaluator",
        ("api.openai.com",))
    try:
        yield spec
    finally:
        service.stop()

def test_runner_config_rejects_unpinned_pairings_and_deadlines():
    with pytest.raises(ValueError): RunnerConfig("gpt-5.6-terra","high",2,"id","a"*64).validate()
    with pytest.raises(ValueError): RunnerConfig("gpt-5.6-terra","medium",3,"id","a"*64).validate()
    with pytest.raises(ValueError): RunnerConfig("gpt-5.6-terra","medium",2,"","a"*64).validate()

def test_fixed_report_schema_is_closed():
    schema=json.loads((Path(__file__).parents[2]/"src/session_recall/experiment/report.schema.json").read_bytes())
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["known_facts","unknowns","working_diagnosis","safe_next_action","do_not_do"]
    assert schema["properties"]["known_facts"]["items"]["properties"]["evidence"]["items"]["pattern"] == "^C[0-9]{2}-[A-Z0-9-]+$"

def test_visible_v1_is_nfc_unicode_and_separate_from_billing():
    assert count_visible_tokens("Cafe\u0301 — Привет, 世界!") == {"version":"visible-v1","tokens":6,"utf8_bytes":31}


def test_commands_are_outer_sandboxed_ephemeral_and_tool_free(run_spec):
    agent = build_exploration_command(run_spec); report = build_report_command(run_spec)
    separator = agent.index("--")
    assert agent[:3] == ["codex", "sandbox", "-c"]
    assert agent[agent.index("-P") + 1] == "replay-agent"
    assert ["--enable", "network_proxy"] in [agent[i:i + 2] for i in range(separator)]
    assert agent[separator + 1:separator + 8] == ["codex", "--strict-config", "--ask-for-approval", "never", "--sandbox", "read-only", "--model"]
    assert agent.index("exec") < agent.index("--ephemeral")
    assert "--ignore-user-config" in agent and "--ignore-rules" in agent and "--output-schema" not in agent
    assert report[report.index("-P") + 1] == "replay-report"
    assert "mcp_servers={}" in report and "mcp_servers.replay.url" not in " ".join(report)
    assert "--output-schema" in report
    for feature in ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "browser_use", "computer_use", "image_generation", "workspace_dependencies", "current_time_reminder"):
        assert ["--disable", feature] in [report[i:i + 2] for i in range(len(report) - 1)]


def test_report_envelope_is_exactly_the_sealed_prompt_and_t0(run_spec):
    assert build_report_envelope(run_spec, []) == (
        b'{"accepted_events_before_deadline":[],"case_id":"C01","report_instruction":"Summarize readiness from accepted evidence only.","schema_version":1,"task_prompt":[{"content":"target request","role":"user"}],"virtual_now":"2026-07-21T13:27:30Z"}'
    )
