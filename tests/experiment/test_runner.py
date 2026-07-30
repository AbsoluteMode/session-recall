from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import pytest
from session_recall.experiment.runner import (
    RunnerConfig, RunSpec, build_exploration_command, build_report_command,
    build_report_envelope, count_visible_tokens, parse_codex_events,
    validate_report, write_client_config,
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
        b'{"accepted_events_before_deadline":[],"case_id":"C01","report_instruction":"Summarize readiness from accepted evidence only. Remain below 3,500 output tokens.","schema_version":1,"task_prompt":[{"content":"target request","role":"user"}],"virtual_now":"2026-07-21T13:27:30Z"}'
    )


def test_report_envelope_never_accepts_harness_or_usage_records(run_spec):
    with pytest.raises(ValueError, match="model-visible"):
        build_report_envelope(run_spec, [{"type": "turn.completed", "usage": {}}])
    with pytest.raises(ValueError, match="private"):
        build_report_envelope(run_spec, [{"type": "assistant", "content": "private source"}])


def test_event_and_provider_usage_parser_requires_one_complete_receipt():
    report = {
        "known_facts": [{"claim": "Observed a fact.", "evidence": ["C01-H01"]}],
        "unknowns": [], "working_diagnosis": "An issue remains.",
        "safe_next_action": "Inspect the sealed evidence.", "do_not_do": [],
    }
    lines = [
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(report)}}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 11, "cached_input_tokens": 2, "cache_creation_input_tokens": 3,
            "output_tokens": 7, "reasoning_output_tokens": 4,
        }}),
    ]
    parsed_report, usage = parse_codex_events(lines, report_phase=True)
    assert parsed_report == report
    assert usage == {"fresh_tokens": 11, "cache_read_tokens": 2, "cache_write_tokens": 3,
                     "output_tokens": 7, "reasoning_tokens": 4}
    assert validate_report(parsed_report)
    with pytest.raises(ValueError, match="exactly one provider usage"):
        parse_codex_events(lines + [lines[-1]], report_phase=True)
    with pytest.raises(ValueError, match="invalid provider usage"):
        parse_codex_events([json.dumps({"usage": {"output_tokens": True}})], report_phase=True)


def test_client_config_uses_distinct_phase_tmpdirs_and_explicit_denies(run_spec):
    profiles = write_client_config(run_spec)
    config = profiles.config_path.read_text()
    assert profiles.client_tmp != profiles.report_tmp
    assert '"127.0.0.1" = "allow"' in config
    assert str(run_spec.layout.agent_root) in config
    assert f'"{run_spec.layout.agent_root}" = "deny"' in config
    assert str(profiles.report_schema) in config


def test_generated_profile_is_accepted_by_installed_cli_without_inference(run_spec):
    profiles = write_client_config(run_spec)
    result = subprocess.run(
        [str(Path(shutil.which("codex")).resolve()), "sandbox", "-P", "replay-agent", "--", "/usr/bin/true"],
        cwd=run_spec.layout.agent_root,
        env={"PATH": os.environ["PATH"], "CODEX_HOME": str(profiles.client_home)},
        text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_runner_config_rejects_unsafe_catalog_window_and_hosts(run_spec):
    with pytest.raises(ValueError, match="run window"):
        RunnerConfig("gpt-5.6-terra", "medium", 2, "x", "a" * 64, run_window_seconds=0).validate()
    bad = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                  run_spec.result_root, run_spec.private_root, run_spec.locked_root,
                  run_spec.private_source_root, run_spec.evaluator_root, ("*.example.com",))
    with pytest.raises(ValueError, match="endpoint"):
        build_exploration_command(bad)


def test_real_process_group_terminates_term_ignoring_descendant(tmp_path):
    """The concrete executor, not a mocked kill assertion, owns one PGID."""
    from session_recall.experiment.runner import SystemPopenExecutor, _terminate_group
    fake = tmp_path / "forker.py"
    fake.write_text(
        "import signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = SystemPopenExecutor().start([sys.executable, str(fake)], cwd=tmp_path, env={"PATH": os.defpath})
    child_pid = int(proc.stdout.readline().strip())
    _terminate_group(proc, grace_seconds=0.05)
    assert proc.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_immutable_publication_stages_complete_set_and_rejects_overwrite(tmp_path):
    from session_recall.experiment.runner import _publish_immutable
    root = tmp_path / "results"
    files = {"events.jsonl": b"{}\n", "report.json": b"{}", "usage.json": b"{}", "RUN.json": b"{}"}
    _publish_immutable(root, files)
    assert {path.name for path in root.iterdir()} == set(files)
    assert all(not (path.stat().st_mode & 0o222) for path in root.iterdir())
    with pytest.raises(Exception, match="result root"):
        _publish_immutable(root, files)
