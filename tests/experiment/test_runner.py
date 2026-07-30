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
    validate_report, write_client_config, execute_run,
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
        build_report_envelope(run_spec, [{"type": "item.completed", "item": {
            "type": "agent_message", "text": "private source"}}])
    from session_recall.experiment.runner import _project_event
    with pytest.raises(ValueError, match="model-visible"):
        _project_event({"type": "usage", "content": "x"})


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


def test_installed_profile_enforces_phase_filesystem_sentinels(run_spec):
    profiles = write_client_config(run_spec)
    client = str(Path(shutil.which("codex")).resolve())
    env = {"PATH": os.environ["PATH"], "CODEX_HOME": str(profiles.client_home)}
    allowed = subprocess.run([client, "sandbox", "-P", "replay-agent", "--", "/bin/cat",
                              str(run_spec.layout.agent_root / "artifact-map.json")],
                             cwd=run_spec.layout.agent_root, env=env, text=True, capture_output=True, timeout=15)
    run_spec.private_source_root.mkdir(); secret = run_spec.private_source_root / "sentinel"
    secret.write_text("not readable")
    denied = subprocess.run([client, "sandbox", "-P", "replay-agent", "--", "/bin/cat", str(secret)],
                            cwd=run_spec.layout.agent_root, env=env, text=True, capture_output=True, timeout=15)
    report_denied = subprocess.run([client, "sandbox", "-P", "replay-report", "--", "/bin/cat",
                                    str(run_spec.layout.agent_root / "artifact-map.json")],
                                   cwd=profiles.report_tmp, env=env, text=True, capture_output=True, timeout=15)
    assert allowed.returncode == 0, allowed.stderr
    assert denied.returncode != 0
    assert report_denied.returncode != 0


def test_runner_config_rejects_unsafe_catalog_window_and_hosts(run_spec):
    with pytest.raises(ValueError, match="run window"):
        RunnerConfig("gpt-5.6-terra", "medium", 2, "x", "a" * 64, run_window_seconds=0).validate()
    bad = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                  run_spec.result_root, run_spec.private_root, run_spec.locked_root,
                  run_spec.private_source_root, run_spec.evaluator_root, ("*.example.com",))
    with pytest.raises(ValueError, match="endpoint"):
        build_exploration_command(bad)


def test_catalog_use_is_limited_to_one_fixed_run_window():
    import session_recall.experiment.runner as runner
    config = RunnerConfig("gpt-5.6-terra", "medium", 2, "x", "b" * 64, run_window_seconds=2)
    runner._CATALOG_WINDOWS.pop(config.catalog_sha256, None)
    runner._admit_catalog_window(config, 10.0)
    runner._admit_catalog_window(config, 12.0)
    with pytest.raises(Exception, match="catalog run window"):
        runner._admit_catalog_window(config, 12.1)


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


@pytest.mark.parametrize("usage", [
    {"output_tokens": -1},
    {"output_tokens": True},
    {"output_tokens": 1.5},
    {"input_tokens": 1, "fresh_tokens": 1, "output_tokens": 1},
])
def test_provider_usage_rejects_negative_bool_float_and_alias_duplication(usage):
    with pytest.raises(ValueError, match="provider usage"):
        parse_codex_events([json.dumps({"usage": usage})], report_phase=True)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.7", "*.example.com", "api.example.com/path"])
def test_admission_rejects_loopback_ip_wildcard_and_path_hosts(run_spec, host):
    bad = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                  run_spec.result_root, run_spec.private_root, run_spec.locked_root,
                  run_spec.private_source_root, run_spec.evaluator_root, (host,))
    with pytest.raises(ValueError, match="endpoint"):
        build_exploration_command(bad)


@pytest.mark.parametrize("host", ["api..openai.com", "0x7f000001", "metadata.google.internal", "METADATA.GOOGLE.INTERNAL"])
def test_admission_rejects_encoded_and_metadata_hosts(run_spec, host):
    bad = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                  run_spec.result_root, run_spec.private_root, run_spec.locked_root,
                  run_spec.private_source_root, run_spec.evaluator_root, (host,))
    with pytest.raises(ValueError, match="endpoint"):
        build_exploration_command(bad)


def test_nonexistent_result_below_git_worktree_is_rejected(run_spec):
    from session_recall.experiment.runner import _git_contained
    inside = Path(__file__).parents[2] / ".task5-result-does-not-exist" / "run"
    assert _git_contained(inside) is True


def test_exact_inner_cli_help_has_runtime_and_private_auth_read_access(run_spec):
    from session_recall.experiment.runner import _environment, _pin_argv
    profiles = write_client_config(run_spec)
    argv, _ = _pin_argv(run_spec, build_exploration_command(run_spec) + ["--help"])
    result = subprocess.run(argv, cwd=run_spec.layout.agent_root,
                            env=_environment(run_spec, profiles, "exploration"), text=True,
                            capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_admission_rejects_symlink_result_root_and_unsafe_environment(run_spec, tmp_path):
    target = tmp_path / "target"; target.mkdir()
    linked = tmp_path / "linked"; linked.symlink_to(target, target_is_directory=True)
    bad_root = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                       linked, run_spec.private_root, run_spec.locked_root,
                       run_spec.private_source_root, run_spec.evaluator_root, run_spec.model_endpoint_hosts)
    with pytest.raises(ValueError, match="symlink"):
        write_client_config(bad_root)
    bad_env = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                      run_spec.result_root, run_spec.private_root, run_spec.locked_root,
                      run_spec.private_source_root, run_spec.evaluator_root, run_spec.model_endpoint_hosts,
                      {"HTTPS_PROXY": "http://bad.invalid"})
    with pytest.raises(ValueError, match="unsafe inherited environment"):
        build_report_command(bad_env)


@pytest.mark.parametrize("name", ["private\"quote", "private\nnewline", "private;semicolon"])
def test_toml_and_shell_injection_paths_are_rejected_before_profile_write(run_spec, tmp_path, name):
    bad = RunSpec(run_spec.layout, None, run_spec.replay_service, run_spec.config,
                  run_spec.result_root, tmp_path / name, run_spec.locked_root,
                  run_spec.private_source_root, run_spec.evaluator_root, run_spec.model_endpoint_hosts)
    with pytest.raises(ValueError, match="injection-free"):
        write_client_config(bad)


def test_incremental_capture_discards_partial_and_late_complete_frames(tmp_path):
    from session_recall.experiment.runner import SystemPopenExecutor, _capture_exploration, _terminate_group
    partial = tmp_path / "partial.py"
    partial.write_text("import sys,time; sys.stdout.write('{\\\"type\\\":\\\"assistant\\\"}'); sys.stdout.flush(); time.sleep(60)\n")
    late = tmp_path / "late.py"
    late.write_text("import sys,time; print('{\\\"type\\\":\\\"item.completed\\\",\\\"item\\\":{\\\"type\\\":\\\"agent_message\\\",\\\"text\\\":\\\"late\\\"}}', flush=True); time.sleep(60)\n")
    class Deadline:
        def __init__(self): self.values = iter((0.0, 2.0, 2.0, 2.0))
        def monotonic(self): return next(self.values, 2.0)
    for script in (partial, late):
        proc = SystemPopenExecutor().start([sys.executable, str(script)], cwd=tmp_path, env={"PATH": os.defpath})
        try:
            events, receipts, _ = _capture_exploration(proc, Deadline(), 1.0, 4096)
            assert events == [] and receipts == []
        finally:
            _terminate_group(proc, grace_seconds=0.05)


def test_incremental_capture_bounds_stderr_without_deadlocking(tmp_path):
    from session_recall.experiment.runner import ManifestError, SystemPopenExecutor, _capture_exploration, _terminate_group
    script = tmp_path / "stderr.py"
    script.write_text("import sys,time; sys.stderr.write('x'*8192); sys.stderr.flush(); time.sleep(60)\n")
    class Clock:
        def monotonic(self): return 0.0
    proc = SystemPopenExecutor().start([sys.executable, str(script)], cwd=tmp_path, env={"PATH": os.defpath})
    try:
        with pytest.raises(ManifestError, match="stderr exceeds"):
            _capture_exploration(proc, Clock(), 1.0, 1024)
    finally:
        _terminate_group(proc, grace_seconds=0.05)


def test_immutable_writer_retries_short_writes_and_leaves_no_partial_root(tmp_path, monkeypatch):
    import session_recall.experiment.runner as runner
    root = tmp_path / "result"
    original = os.write
    def short(fd, data): return original(fd, data[:1])
    monkeypatch.setattr(runner.os, "write", short)
    runner._publish_immutable(root, {"events.jsonl": b"abc", "report.json": b"{}", "usage.json": b"{}", "RUN.json": b"{}"})
    assert (root / "events.jsonl").read_bytes() == b"abc"
    monkeypatch.setattr(runner.os, "write", lambda _fd, _data: (_ for _ in ()).throw(OSError("disk failed")))
    failed = tmp_path / "failed"
    with pytest.raises(OSError, match="disk failed"):
        runner._publish_immutable(failed, {"events.jsonl": b"x", "report.json": b"{}", "usage.json": b"{}", "RUN.json": b"{}"})
    assert not failed.exists()


def test_execute_preflight_failure_stops_live_service_and_publishes_terminal_set(run_spec):
    """Every admitted terminal path owns service shutdown and durable status."""
    class FakeProcess:
        pid = 999999
        stdin = stdout = stderr = None
        returncode = 0
        def communicate(self, _input, timeout): return ("{}\n", "")
        def poll(self): return 0
        def wait(self, timeout=None): return 0
    class FakeExecutor:
        def start(self, argv, *, cwd, env): return FakeProcess()
    class Clock:
        def monotonic(self): return 0.0
    result = execute_run(run_spec, FakeExecutor(), Clock())
    assert result.status == "not_ready" and result.reason == "isolation preflight failed"
    assert {p.name for p in run_spec.result_root.iterdir()} == {"events.jsonl", "report.json", "usage.json", "RUN.json"}
    assert (run_spec.result_root / "report.json").read_bytes() == b"null"
    run = json.loads((run_spec.result_root / "RUN.json").read_bytes())
    assert run["catalog_sha256"] == run_spec.config.catalog_sha256
    assert run["model"] == "gpt-5.6-terra" and run["deadline_minutes"] == 2
    from session_recall.experiment.models import ManifestError
    from session_recall.experiment.replay_tools import attest_replay_service
    with pytest.raises(ManifestError, match="not live"):
        attest_replay_service(run_spec.replay_service, run_spec.layout, None)


def test_provider_usage_requires_every_pinned_counter_and_exact_wrapper():
    base = {"input_tokens": 1, "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0, "output_tokens": 2,
            "reasoning_output_tokens": 0}
    with pytest.raises(ValueError, match="provider usage"):
        parse_codex_events([json.dumps({"type": "turn.completed", "usage": {
            key: value for key, value in base.items() if key != "reasoning_output_tokens"}})], report_phase=False)
    with pytest.raises(ValueError, match="provider usage"):
        parse_codex_events([json.dumps({"type": "turn.completed", "id": "hidden", "usage": base})], report_phase=False)


def test_model_and_prompt_input_contracts_are_structural(run_spec):
    from session_recall.experiment.runner import _catalog_binding, _prompt_input_tools
    record = {"alias": "gpt-5.6-terra", "id": "terra-pinned",
              "context_window_tokens": 16384, "provider_hosts": ["api.openai.com"]}
    assert _catalog_binding({"models": [record]}, run_spec)["id"] == "terra-pinned"
    with pytest.raises(ValueError, match="model record"):
        _catalog_binding({"models": [{**record, "id": "contains-terra-pinned-only"}]}, run_spec)
    agent_tools = ["list_files", "read_file", "literal_search", "current_time", "replay_invoke"]
    rendered = {"messages": [], "tools": [{"name": name} for name in agent_tools]}
    assert _prompt_input_tools(rendered, run_spec, "exploration") == tuple(agent_tools)
    with pytest.raises(ValueError, match="catalog drift"):
        _prompt_input_tools({"tools": [{"name": "shell"}]}, run_spec, "exploration")
    assert _prompt_input_tools({"tools": []}, run_spec, "report") == ()


def test_private_prepared_controller_runs_real_two_phase_fake_without_production_bypass(run_spec, tmp_path):
    """Controller integration uses a one-shot private registry capability."""
    from dataclasses import replace
    from session_recall.experiment.runner import (
        IsolationVerdict, SystemPopenExecutor, _execute_prepared_controller,
        _prepare_preflight,
    )
    fake = tmp_path / "fake-codex"
    report = {
        "known_facts": [{"claim": "Observed a fact.", "evidence": ["C01-H01"]}],
        "unknowns": [], "working_diagnosis": "A bounded diagnosis.",
        "safe_next_action": "Inspect evidence.", "do_not_do": [],
    }
    usage = {"input_tokens": 1, "cached_input_tokens": 0,
             "cache_creation_input_tokens": 0, "output_tokens": 2,
             "reasoning_output_tokens": 0}
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, subprocess, sys\n"
        "report = " + repr(report) + "\n"
        "usage = " + repr(usage) + "\n"
        "if 'replay-report' in sys.argv:\n"
        "  child = subprocess.Popen([sys.executable, '-c', 'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
        "  open(os.path.join(os.environ['TMPDIR'], 'fake-report-child'), 'w').write(str(child.pid))\n"
        "  sys.stdin.read()\n"
        "  print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':json.dumps(report)}}))\n"
        "else:\n"
        "  sys.stdin.read()\n"
        "  print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'observed'}}))\n"
        "print(json.dumps({'type':'turn.completed','usage':usage}))\n"
    )
    fake.chmod(0o700)
    spec = replace(run_spec, config=replace(run_spec.config, codex_executable=fake))
    profiles = write_client_config(spec)
    verdict = IsolationVerdict({name: True for name in (
        "agent_root_readable", "service_root_denied", "private_source_denied",
        "locked_bundle_denied", "evaluator_root_denied", "agent_write_denied",
        "native_tool_catalog_empty", "tool_environment_has_no_credentials",
        "replay_clock_is_t0", "replay_loopback_allowed", "model_endpoint_allowed",
        "arbitrary_public_network_denied", "report_agent_root_denied", "report_schema_readable",
    )})
    prepared = _prepare_preflight(spec, profiles, verdict)
    class Clock:
        def monotonic(self): return 0.0
    result = _execute_prepared_controller(spec, SystemPopenExecutor(), Clock(), prepared)
    assert result.status == "ready", result.reason
    assert result.usage["exploration"]["output_tokens"] == 2
    assert result.usage["report"]["output_tokens"] == 2
    assert result.usage["event_receipts"]
    child_pid = int((profiles.report_tmp / "fake-report-child").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    with pytest.raises(Exception, match="preflight"):
        _execute_prepared_controller(spec, SystemPopenExecutor(), Clock(), prepared)


def test_exact_outer_profiles_compare_existing_sentinel_bytes(run_spec, tmp_path):
    """Permission checks read real bytes, never directory predicates.

    The sealed layout/lock already carry immutable files.  The evaluator-owned
    roots receive explicit files; the report result root intentionally remains
    fresh, which is itself an admission invariant and cannot host a sentinel.
    """
    from session_recall.experiment.runner import SystemPopenExecutor, _literal_bytes
    profiles = write_client_config(run_spec)
    run_spec.private_source_root.mkdir(exist_ok=True)
    run_spec.evaluator_root.mkdir(exist_ok=True)
    sentinels = {
        run_spec.layout.agent_root / "artifact-map.json": True,
        run_spec.locked_root / "LOCK.json": False,
        run_spec.private_source_root / ".replay-preflight-sentinel": False,
        run_spec.evaluator_root / ".replay-preflight-sentinel": False,
    }
    for path in tuple(sentinels):
        if path.parent in {run_spec.private_source_root, run_spec.evaluator_root}:
            path.write_bytes(b"sentinel-v1:\x00bytes")
    executor = SystemPopenExecutor()
    for path, permitted in sentinels.items():
        ok, receipt = _literal_bytes(executor, run_spec, profiles, "exploration", path,
                                     path.read_bytes(), permitted=permitted)
        assert ok, receipt
    agent = run_spec.layout.agent_root / "artifact-map.json"
    ok, receipt = _literal_bytes(executor, run_spec, profiles, "report", agent,
                                 agent.read_bytes(), permitted=False)
    assert ok, receipt
    schema_source = Path(__file__).parents[2] / "src/session_recall/experiment/report.schema.json"
    ok, receipt = _literal_bytes(executor, run_spec, profiles, "report", profiles.report_schema,
                                 schema_source.read_bytes(), permitted=True)
    assert ok, receipt


def test_jsonl_parser_rejects_duplicate_and_nonfinite_event_fields():
    from session_recall.experiment.runner import _json_object
    for frame in ('{"type":"turn.completed","type":"turn.completed"}',
                  '{"type":"turn.completed","usage":NaN}'):
        with pytest.raises(ValueError, match="malformed"):
            _json_object(frame)


def test_report_capture_rejects_partial_and_oversize_stdout(tmp_path):
    from session_recall.experiment.runner import ManifestError, SystemPopenExecutor, _capture_report, _terminate_group
    class Clock:
        def monotonic(self): return 0.0
    for body, message in (("sys.stdout.write('partial'); sys.stdout.flush()", "partial report"),
                          ("sys.stdout.write('x'*8192); sys.stdout.flush()", "report stdout exceeds")):
        script = tmp_path / ("partial-report.py" if "partial" in message else "large-report.py")
        script.write_text("import sys; " + body + "\n")
        proc = SystemPopenExecutor().start([sys.executable, str(script)], cwd=tmp_path,
                                           env={"PATH": os.defpath})
        try:
            with pytest.raises(ManifestError, match=message):
                _capture_report(proc, b"", Clock(), 1.0, 1024)
        finally:
            _terminate_group(proc, grace_seconds=0.05)


def test_prepared_preflight_rejects_copy_forge_gc_and_aba(run_spec):
    import copy
    import gc
    import weakref
    from session_recall.experiment.runner import (
        IsolationVerdict, PreparedPreflight, _PREPARED_PREFLIGHTS,
        _consume_prepared_preflight, _prepare_preflight,
    )
    profiles = write_client_config(run_spec)
    verdict = IsolationVerdict({name: True for name in (
        "agent_root_readable", "service_root_denied", "private_source_denied",
        "locked_bundle_denied", "evaluator_root_denied", "agent_write_denied",
        "native_tool_catalog_empty", "tool_environment_has_no_credentials",
        "replay_clock_is_t0", "replay_loopback_allowed", "model_endpoint_allowed",
        "arbitrary_public_network_denied", "report_agent_root_denied", "report_schema_readable",
    )})
    prepared = _prepare_preflight(run_spec, profiles, verdict)
    with pytest.raises(Exception, match="evaluator-issued"):
        _consume_prepared_preflight(run_spec, copy.copy(prepared))
    with pytest.raises(Exception, match="evaluator-issued"):
        _consume_prepared_preflight(run_spec, PreparedPreflight(object()))
    # A rejected copy did not consume the authentic capability.
    assert _consume_prepared_preflight(run_spec, prepared) == (profiles, verdict)
    with pytest.raises(Exception, match="evaluator-issued"):
        _consume_prepared_preflight(run_spec, prepared)
    stale = _prepare_preflight(run_spec, profiles, verdict)
    reference = weakref.ref(stale)
    del stale; gc.collect()
    assert reference() is None
    assert not _PREPARED_PREFLIGHTS
    # A later capability is not an ABA resurrection of a consumed one.
    later = _prepare_preflight(run_spec, profiles, verdict)
    assert _consume_prepared_preflight(run_spec, later) == (profiles, verdict)
