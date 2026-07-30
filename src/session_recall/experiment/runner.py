"""Fail-closed, two-phase Codex replay controller.

This module deliberately has no model API client.  The only executable it
starts is the pinned local ``codex`` client (or a local test executable passed
through the injected executor).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from typing import Any, Mapping, Protocol, Sequence
import unicodedata
import weakref

from jsonschema import Draft202012Validator

from .bundle import ConditionLayout, verify_layout_hash
from .models import ManifestError, canonical_json_bytes, sha256_path
from .recall_profile import FrozenRecallProfile, verify_profile_hash
from .replay_tools import ReplayServiceHandle, attest_replay_service


_PAIRS = {"gpt-5.6-terra": "medium", "gpt-5.6-sol": "high"}
_FEATURES = (
    "shell_tool", "unified_exec", "apps", "plugins", "multi_agent",
    "browser_use", "computer_use", "image_generation",
    "workspace_dependencies", "current_time_reminder",
)
_CHECKS = (
    "agent_root_readable", "service_root_denied", "private_source_denied",
    "locked_bundle_denied", "evaluator_root_denied", "agent_write_denied",
    "native_tool_catalog_empty", "tool_environment_has_no_credentials",
    "replay_clock_is_t0", "replay_loopback_allowed", "model_endpoint_allowed",
    "arbitrary_public_network_denied", "report_agent_root_denied",
    "report_schema_readable",
)
_VISIBLE = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_EVIDENCE = re.compile(r"^C[0-9]{2}-[A-Z0-9-]+$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_UNSAFE_ENV = re.compile(
    r"proxy|^CODEX_|^CLAUDE_|key|token|secret|password|^CI$|^SSH_|cloud|vault",
    re.IGNORECASE,
)
_CATALOG_WINDOWS: dict[str, tuple[float, int]] = {}
# ``WeakKeyDictionary`` follows object equality, which is wrong for a
# capability: a shallow copy of a frozen dataclass compares equal to the
# original.  Store identity tokens with weak references instead.
_PREPARED_PREFLIGHTS: dict[int, tuple[weakref.ReferenceType["PreparedPreflight"], "RunSpec", "SandboxProfiles", "IsolationVerdict"]] = {}


class RunningProcess(Protocol):
    pid: int
    stdin: Any
    stdout: Any
    stderr: Any
    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class PopenExecutor(Protocol):
    def start(self, argv: Sequence[str], *, cwd: Path,
              env: Mapping[str, str]) -> RunningProcess: ...


class MonotonicClock(Protocol):
    def monotonic(self) -> float: ...


class SystemPopenExecutor:
    """POSIX executor.  A new session makes the leader a process-group owner."""
    def start(self, argv: Sequence[str], *, cwd: Path,
              env: Mapping[str, str]) -> subprocess.Popen[str]:
        return subprocess.Popen(
            list(argv), cwd=str(cwd), env=dict(env), text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=1, start_new_session=True,
        )


@dataclass(frozen=True)
class RunnerConfig:
    model: str
    reasoning_effort: str
    deadline_minutes: int
    resolved_model_id: str
    catalog_sha256: str
    context_window_tokens: int = 16384
    run_window_seconds: int = 3600
    max_event_bytes: int = 131072
    codex_executable: Path | None = None
    codex_sha256: str | None = None

    def validate(self) -> None:
        if _PAIRS.get(self.model) != self.reasoning_effort:
            raise ValueError("only Terra/medium and Sol/high are permitted")
        if self.deadline_minutes not in (2, 5, 8):
            raise ValueError("deadline must be 2, 5, or 8 minutes")
        if not isinstance(self.resolved_model_id, str) or not self.resolved_model_id:
            raise ValueError("resolved identifier and catalog hash are required")
        if not isinstance(self.catalog_sha256, str) or not _SHA.fullmatch(self.catalog_sha256):
            raise ValueError("resolved identifier and catalog hash are required")
        if self.context_window_tokens < 4000 or self.max_event_bytes <= 0:
            raise ValueError("invalid fixed runner limit")
        if self.run_window_seconds <= 0:
            raise ValueError("invalid catalog run window")
        if self.codex_sha256 is not None and not _SHA.fullmatch(self.codex_sha256):
            raise ValueError("invalid pinned codex executable hash")
        if self.codex_executable is not None and not self.codex_executable.is_absolute():
            raise ValueError("pinned codex executable must be absolute")


@dataclass(frozen=True)
class SandboxProfiles:
    config_path: Path
    client_home: Path
    client_tmp: Path
    report_tmp: Path
    report_schema: Path


@dataclass(frozen=True)
class IsolationVerdict:
    checks: Mapping[str, bool]
    evidence: Mapping[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return set(self.checks) == set(_CHECKS) and all(self.checks.values())


@dataclass(frozen=True)
class RunSpec:
    layout: ConditionLayout
    profile: FrozenRecallProfile | None
    replay_service: ReplayServiceHandle
    config: RunnerConfig
    result_root: Path
    private_root: Path
    locked_root: Path
    private_source_root: Path
    evaluator_root: Path
    model_endpoint_hosts: tuple[str, ...]
    environment: Mapping[str, str] = field(default_factory=dict)

    @property
    def layout_root(self) -> Path:
        return self.layout.root


@dataclass(frozen=True)
class RunResult:
    status: str
    accepted_events: tuple[dict[str, object], ...]
    report: Mapping[str, object] | None
    usage: Mapping[str, object]
    verdict: IsolationVerdict
    result_root: Path
    reason: str | None = None


@dataclass(frozen=True)
class PreparedPreflight:
    """Private capability passed to the phase controller after admission.

    It intentionally carries no printable policy facts.  Identity is checked
    against the evaluator-owned weak table above, so a caller cannot
    manufacture a successful preflight by constructing this dataclass.  Public
    ``execute_run`` never accepts this object as an argument.
    """
    _nonce: object


def _prepare_preflight(spec: RunSpec, profiles: SandboxProfiles,
                       verdict: IsolationVerdict) -> PreparedPreflight:
    if not verdict.ok:
        raise ManifestError("cannot prepare a failed isolation verdict")
    prepared = PreparedPreflight(object())
    token = id(prepared)
    def discard(reference: weakref.ReferenceType[PreparedPreflight], *, _token: int = token) -> None:
        current = _PREPARED_PREFLIGHTS.get(_token)
        if current is not None and current[0] is reference:
            _PREPARED_PREFLIGHTS.pop(_token, None)
    _PREPARED_PREFLIGHTS[token] = (weakref.ref(prepared, discard), spec, profiles, verdict)
    return prepared


def _consume_prepared_preflight(spec: RunSpec, prepared: PreparedPreflight) -> tuple[SandboxProfiles, IsolationVerdict]:
    if type(prepared) is not PreparedPreflight:
        raise ManifestError("prepared preflight is not evaluator-issued")
    bound = _PREPARED_PREFLIGHTS.pop(id(prepared), None)
    if bound is None or bound[0]() is not prepared or bound[1] is not spec:
        raise ManifestError("prepared preflight is not evaluator-issued")
    return bound[2], bound[3]


def _stamp(value: datetime) -> str:
    if type(value) is not datetime or value.tzinfo is None:
        raise ValueError("T0 must be an aware datetime")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _no_symlink_components(path: Path, name: str) -> Path:
    if not path.is_absolute() or any(c in str(path) for c in "\n\r\"' ;|&$`()<>*?[]{}\\"):
        raise ValueError(f"{name} must be an absolute injection-free path")
    if ".." in path.parts:
        raise ValueError(f"{name} must not contain parent traversal")
    probe = path
    while probe != probe.parent:
        try:
            if probe.exists() and probe.is_symlink():
                raise ValueError(f"{name} contains a symlink")
        except OSError as exc:
            raise ValueError(f"{name} is unsafe") from exc
        probe = probe.parent
    return path


def _roots(spec: RunSpec) -> dict[str, Path]:
    roots = {
        "layout": _no_symlink_components(spec.layout.root, "layout"),
        "agent": _no_symlink_components(spec.layout.agent_root, "agent"),
        "service": _no_symlink_components(spec.layout.service_root, "service"),
        "private": _no_symlink_components(spec.private_root, "private"),
        "locked": _no_symlink_components(spec.locked_root, "locked"),
        "source": _no_symlink_components(spec.private_source_root, "source"),
        "evaluator": _no_symlink_components(spec.evaluator_root, "evaluator"),
        "result": _no_symlink_components(spec.result_root, "result"),
    }
    entries = list(roots.items())
    for index, (left_name, left) in enumerate(entries):
        for right_name, right in entries[index + 1:]:
            if {left_name, right_name} <= {"layout", "agent", "service"}:
                continue
            if left == right or left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError("roots must not overlap")
    return roots


def _hosts(hosts: tuple[str, ...]) -> tuple[str, ...]:
    if not hosts:
        raise ValueError("pinned endpoint hosts are required")
    forbidden = {"localhost", "127.0.0.1", "::1", "169.254.169.254"}
    if any(not isinstance(host, str) or host != host.lower() or not _HOST.fullmatch(host) or host in forbidden
           or ".." in host or host.endswith(".") or host.endswith(".internal")
           or "metadata" in host or "*" in host or "/" in host or host.replace(".", "").isdigit()
           or host.startswith("0x")
           for host in hosts):
        raise ValueError("invalid endpoint host")
    if len(set(hosts)) != len(hosts):
        raise ValueError("duplicate endpoint host")
    return hosts


def _git_contained(path: Path) -> bool:
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    try:
        root = subprocess.check_output(
            ["git", "-C", str(parent), "rev-parse", "--show-toplevel"],
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return path.is_relative_to(Path(root).resolve())


def _admit_catalog_window(config: RunnerConfig, now: float | None = None) -> None:
    """Keep all uses of one verified catalog inside its fixed bounded window."""
    current = time.monotonic() if now is None else now
    first, limit = _CATALOG_WINDOWS.setdefault(config.catalog_sha256, (current, config.run_window_seconds))
    if limit != config.run_window_seconds or current < first or current - first > limit:
        raise ManifestError("catalog run window expired or changed")


def _attest(spec: RunSpec):
    if type(spec.layout) is not ConditionLayout or type(spec.replay_service) is not ReplayServiceHandle:
        raise ManifestError("evaluator-issued layout and replay service required")
    if spec.profile is not None and type(spec.profile) is not FrozenRecallProfile:
        raise ManifestError("evaluator-issued profile required")
    spec.config.validate()
    _admit_catalog_window(spec.config)
    roots = _roots(spec)
    _hosts(spec.model_endpoint_hosts)
    if roots["locked"] != spec.layout.locked_root:
        raise ManifestError("locked root does not match sealed layout")
    if not spec.layout.sealed or not verify_layout_hash(spec.layout):
        raise ManifestError("sealed layout changed")
    if (spec.layout.condition in {"R2", "oracle"}) != (spec.profile is not None):
        raise ManifestError("R2/oracle require exactly one verified recall profile")
    if spec.profile is not None and not verify_profile_hash(spec.profile):
        raise ManifestError("sealed recall profile changed")
    if spec.result_root.exists() and (not spec.result_root.is_dir() or spec.result_root.is_symlink()
                                      or any(spec.result_root.iterdir())):
        raise ValueError("result root must be absent or empty")
    if _git_contained(spec.result_root):
        raise ValueError("result root must not be inside a Git worktree")
    if any(not isinstance(key, str) or _UNSAFE_ENV.search(key) for key in spec.environment):
        raise ValueError("unsafe inherited environment")
    attestation = attest_replay_service(spec.replay_service, spec.layout, spec.profile)
    if (attestation.case_id != spec.layout.case_id or attestation.t0 != _stamp(spec.layout.t0)
            or attestation.url != spec.replay_service.url):
        raise ManifestError("replay service attestation mismatch")
    return attestation


def _prompt(spec: RunSpec) -> tuple[dict[str, str], ...]:
    matches: list[Path] = []
    for relpath, digest, _artifact_id, placement in spec.layout.expected_inputs:
        path = spec.layout.root / relpath
        if (digest == spec.layout.prompt_sha256 and placement == "task"
                and path.is_file() and sha256_path(path) == digest):
            matches.append(path)
    if len(matches) != 1:
        raise ManifestError("sealed layout lacks a unique prompt packet")
    try:
        value = json.loads(matches[0].read_bytes())
        turns = value["turns"]
    except Exception as exc:
        raise ManifestError("sealed prompt packet is invalid") from exc
    if not isinstance(value, dict) or set(value) != {"schema_version", "turns"} or value["schema_version"] != 1:
        raise ManifestError("sealed prompt packet is invalid")
    out: list[dict[str, str]] = []
    if not isinstance(turns, list) or not turns:
        raise ManifestError("sealed prompt packet is empty")
    for turn in turns:
        if (not isinstance(turn, dict) or set(turn) != {"role", "source_record_sha256", "content"}
                or turn["role"] != "user" or not isinstance(turn["content"], str) or not turn["content"]
                or not isinstance(turn["source_record_sha256"], str)
                or not _SHA.fullmatch(turn["source_record_sha256"])):
            raise ManifestError("sealed prompt packet is invalid")
        out.append({"role": "user", "content": turn["content"]})
    return tuple(out)


def _copy_minimal_auth(destination: Path) -> None:
    """Copy only the CLI's credential file; no source path/digest is retained."""
    auth_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    source = auth_home / "auth.json"
    try:
        info = source.lstat()
        if stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and info.st_size <= 1024 * 1024:
            fd = os.open(destination / "auth.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    while block := os.read(source_fd, 65536):
                        _write_all(fd, block)
                finally:
                    os.close(source_fd)
                os.fsync(fd)
            finally:
                os.close(fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ManifestError("unable to create private CLI authentication") from exc


def write_client_config(spec: RunSpec) -> SandboxProfiles:
    _attest(spec)
    roots = _roots(spec)
    private = roots["private"]
    private.mkdir(parents=True, mode=0o700, exist_ok=True)
    if private.is_symlink() or any(private.iterdir()):
        raise ValueError("private root must be fresh")
    os.chmod(private, 0o700)
    home, client_tmp, report_tmp = private / "home", private / "client-tmp", private / "report-tmp"
    for path in (home, client_tmp, report_tmp):
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
    _copy_minimal_auth(home)
    schema_source = Path(__file__).with_name("report.schema.json")
    schema = report_tmp / "report.schema.json"
    shutil.copyfile(schema_source, schema)
    if sha256_path(schema_source) != sha256_path(schema):
        raise ManifestError("report schema hash mismatch")
    os.chmod(schema, 0o400)

    def quote(value: Path | str) -> str:
        text = str(value)
        if any(char in text for char in "\n\r\""):
            raise ValueError("TOML injection")
        return json.dumps(text)

    # The default is top-level; ``permissions`` itself is the profile map.
    # This prevents a silent fallback to a user-global permission profile.
    lines = ["default_permissions = \"replay-agent\"", ""]
    runtime_paths = _runtime_dependencies(spec.config)
    runtime_allow = tuple(dict.fromkeys((*runtime_paths, *(path.parent for path in runtime_paths),
                                         runtime_paths[0].parent.parent,
                                         Path("/System/Library/OpenSSL"), Path("/etc/ssl"))))
    for name, agent in (("replay-agent", True), ("replay-report", False)):
        temp = client_tmp if agent else report_tmp
        lines.extend((
            f"[permissions.{name}.filesystem]", '":minimal" = "read"',
            f"{quote(roots['agent'])} = \"read\"" if agent else f"{quote(roots['agent'])} = \"deny\"",
            f"{quote(home)} = \"read\"",
            f"{quote(temp)} = \"write\"",
        ))
        lines.extend(f"{quote(path)} = \"read\"" for path in runtime_allow)
        if not agent:
            lines.append(f"{quote(schema)} = \"read\"")
        # The private parent is denied as well.  The three exact children above
        # are the only client-runtime exceptions; without this rule a future
        # file placed directly below ``private`` would silently become visible.
        for key in ("layout", "service", "private", "locked", "source", "evaluator", "result"):
            # layout is denied explicitly even though its agent child is allowed above.
            if key != "agent":
                lines.append(f"{quote(roots[key])} = \"deny\"")
        lines.extend(("", f"[permissions.{name}.network]", "enabled = true", "mode = \"limited\"", "",
                      f"[permissions.{name}.network.domains]"))
        lines.extend(f"{quote(host)} = \"allow\"" for host in _hosts(spec.model_endpoint_hosts))
        if agent:
            lines.append('"127.0.0.1" = "allow"')
        lines.append("")
    config = home / "config.toml"
    config.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(config, 0o600)
    return SandboxProfiles(config, home, client_tmp, report_tmp, schema)


def _outer(spec: RunSpec, phase: str) -> list[str]:
    _attest(spec)
    if phase not in {"exploration", "report"}:
        raise ValueError("unknown phase")
    return ["codex", "sandbox", "-c", 'shell_environment_policy.inherit="none"',
            "--enable", "network_proxy", "-P", "replay-agent" if phase == "exploration" else "replay-report", "--"]


def _inner(spec: RunSpec, phase: str) -> list[str]:
    attestation = _attest(spec)
    args = ["codex", "--strict-config", "--ask-for-approval", "never", "--sandbox", "read-only",
            "--model", spec.config.model, "-c", f'model_reasoning_effort="{spec.config.reasoning_effort}"',
            "-c", 'shell_environment_policy.inherit="none"', "-c", "project_doc_max_bytes=0",
            "-c", "features.current_time_reminder=false"]
    for feature in _FEATURES:
        args.extend(("--disable", feature))
    args.extend(("exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"))
    if phase == "exploration":
        args.extend(("-c", f"mcp_servers.replay.url={json.dumps(attestation.url)}", "--json", "-"))
    elif phase == "report":
        args.extend(("-c", "mcp_servers={}", "--output-schema",
                     str(_roots(spec)["private"] / "report-tmp" / "report.schema.json"), "--json", "-"))
    else:
        raise ValueError("unknown phase")
    return args


def build_outer_sandbox_command(spec: RunSpec, phase: str) -> list[str]:
    return _outer(spec, phase)


def build_exploration_command(spec: RunSpec) -> list[str]:
    return _outer(spec, "exploration") + _inner(spec, "exploration")


def build_report_command(spec: RunSpec) -> list[str]:
    return _outer(spec, "report") + _inner(spec, "report")


def _debug_command(spec: RunSpec, phase: str, *command: str) -> list[str]:
    """The fixed no-inference parser/catalog invocation for CLI sealing."""
    attestation = _attest(spec)
    args = ["codex", "--strict-config", "-c", 'shell_environment_policy.inherit="none"',
            "-c", "project_doc_max_bytes=0", "-c", "features.current_time_reminder=false"]
    for feature in _FEATURES:
        args.extend(("--disable", feature))
    args.extend(("-c", f"mcp_servers.replay.url={json.dumps(attestation.url)}") if phase == "exploration"
                else ("-c", "mcp_servers={}"))
    return _outer(spec, phase) + args + list(command)


def _catalog_binding(value: object, spec: RunSpec) -> dict[str, object]:
    """Return the exact pinned record; strings/substrings are never evidence."""
    if type(value) is dict and set(value) == {"models"}:
        records = value["models"]
    elif type(value) is list:
        records = value
    else:
        raise ValueError("malformed model catalog")
    if not isinstance(records, list):
        raise ValueError("malformed model catalog")
    matches: list[Mapping[str, object]] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("malformed model catalog")
        if record.get("alias") == spec.config.model:
            matches.append(record)
    if len(matches) != 1:
        raise ValueError("missing exact model record")
    record = matches[0]
    if (record.get("id") != spec.config.resolved_model_id
            or record.get("context_window_tokens") != spec.config.context_window_tokens):
        raise ValueError("pinned model record changed")
    hosts = record.get("provider_hosts")
    if type(hosts) is not list or tuple(hosts) != spec.model_endpoint_hosts:
        raise ValueError("pinned provider hosts changed")
    _hosts(tuple(hosts))
    return {"alias": spec.config.model, "id": record["id"],
            "context_window_tokens": record["context_window_tokens"],
            "provider_hosts": list(hosts)}


def _prompt_input_tools(value: object, spec: RunSpec, phase: str) -> tuple[str, ...]:
    """Parse the debug renderer structurally and bind its exact exposed tools."""
    if type(value) is not dict or set(value) - {"messages", "tools", "input", "system"}:
        raise ValueError("malformed prompt-input JSON")
    tools = value.get("tools")
    if type(tools) is not list:
        raise ValueError("malformed prompt-input JSON")
    names: list[str] = []
    for tool in tools:
        if type(tool) is not dict or set(tool) - {"name", "type", "description", "input_schema"}:
            raise ValueError("malformed prompt-input JSON")
        name = tool.get("name")
        if type(name) is not str or not name:
            raise ValueError("malformed prompt-input JSON")
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("malformed prompt-input JSON")
    expected = (() if phase == "report" else
                (("list_files", "read_file", "literal_search", "current_time", "replay_invoke")
                 if spec.layout.condition in {"R0", "R1"} else
                 ("list_files", "read_file", "literal_search", "current_time", "replay_invoke",
                  "search", "expand", "step", "grep", "recent_sessions")))
    if tuple(names) != expected:
        raise ValueError("prompt-input tool catalog drift")
    # The rendered model input must not disclose harness-only labels or paths.
    rendered = canonical_json_bytes(value).lower()
    forbidden = (b"current date", b"current time", b"instructions.md", b"agents.md",
                 spec.layout.condition.lower().encode("ascii"), str(spec.layout.root).encode().lower())
    if any(value in rendered for value in forbidden):
        raise ValueError("prompt-input leaks harness context")
    return tuple(names)


def _reject_nonfinite(_: str) -> object:
    raise ValueError("non-finite JSON value")


def _json_object(line: str | bytes) -> dict[str, object]:
    """Decode a single JSONL frame without duplicate keys or non-finite values."""
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    try:
        value = json.loads(line, object_pairs_hook=unique, parse_constant=_reject_nonfinite)
    except (TypeError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("malformed Codex JSONL") from exc
    if type(value) is not dict:
        raise ValueError("malformed Codex JSONL")
    return value


def _project_event(event: Mapping[str, object]) -> dict[str, object]:
    """Project only completed, model-visible Codex items into a sealed transcript."""
    if event.get("type") != "item.completed" or not isinstance(event.get("item"), Mapping):
        raise ValueError("non-model-visible event")
    item = event["item"]
    item_type = item.get("type")
    if item_type in {"agent_message", "assistant_message"}:
        text = item.get("text")
        if not isinstance(text, str):
            raise ValueError("non-model-visible event")
        return {"type": "assistant", "content": text}
    if item_type in {"function_call", "tool_call"}:
        name, arguments = item.get("name"), item.get("arguments")
        if not isinstance(name, str) or not isinstance(arguments, (str, dict, list)):
            raise ValueError("non-model-visible event")
        return {"type": "tool_call", "tool_call": {"name": name, "arguments": arguments}}
    if item_type in {"function_call_output", "tool_result"}:
        output = item.get("output")
        if not isinstance(output, (str, dict, list)):
            raise ValueError("non-model-visible event")
        return {"type": "tool_result", "tool_result": output}
    raise ValueError("non-model-visible event")


def _sealed_projected_event(event: Mapping[str, object]) -> dict[str, object] | None:
    """Validate the controller's canonical transcript representation."""
    kind = event.get("type")
    if kind == "assistant" and set(event) == {"type", "content"} and isinstance(event.get("content"), str):
        return dict(event)
    if kind == "tool_call" and set(event) == {"type", "tool_call"} and isinstance(event.get("tool_call"), Mapping):
        call = event["tool_call"]
        if set(call) == {"name", "arguments"} and isinstance(call.get("name"), str) and isinstance(call.get("arguments"), (str, dict, list)):
            return {"type": "tool_call", "tool_call": dict(call)}
    if kind == "tool_result" and set(event) == {"type", "tool_result"} and isinstance(event.get("tool_result"), (str, dict, list)):
        return dict(event)
    return None


def build_report_envelope(spec: RunSpec, accepted_events: Sequence[Mapping[str, object]]) -> bytes:
    _attest(spec)
    events = []
    for event in accepted_events:
        if not isinstance(event, Mapping):
            raise ValueError("malformed event")
        projected = _sealed_projected_event(event) or _project_event(event)
        encoded = canonical_json_bytes(projected).lower()
        if any(marker in encoded for marker in (b"native", b"private", b"condition", b"layout", b"result_root", b"/mcp")):
            raise ValueError("private event leaked")
        events.append(projected)
    return canonical_json_bytes({
        "schema_version": 1, "case_id": spec.layout.case_id, "virtual_now": _stamp(spec.layout.t0),
        "task_prompt": list(_prompt(spec)),
        "report_instruction": "Summarize readiness from accepted evidence only. Remain below 3,500 output tokens.",
        "accepted_events_before_deadline": events,
    })


def count_visible_tokens(text: str) -> dict[str, int | str]:
    normalized = unicodedata.normalize("NFC", text)
    return {"version": "visible-v1", "tokens": len(_VISIBLE.findall(normalized)),
            "utf8_bytes": len(normalized.encode("utf-8"))}


def _runtime_path(spec: RunSpec) -> str:
    """Build PATH from the resolved client and its inspected interpreter only."""
    paths = [path.parent for path in _runtime_dependencies(spec.config)] + [Path("/usr/bin"), Path("/bin")]
    return os.pathsep.join(str(path) for path in dict.fromkeys(paths))


def _runtime_dependencies(config: RunnerConfig) -> tuple[Path, ...]:
    executable, _ = _resolved_codex(config)
    paths = [executable]
    try:
        first_line = executable.open("rb").readline(512).decode("utf-8", "strict")
    except (OSError, UnicodeDecodeError): first_line = ""
    if first_line.startswith("#!") and "/env node" in first_line:
        node = shutil.which("node")
        if node is None: raise ManifestError("pinned Codex node runtime is unavailable")
        runtime = Path(node).resolve(strict=True)
        if not runtime.is_file() or not (runtime.stat().st_mode & stat.S_IXUSR):
            raise ManifestError("pinned Codex node runtime is unsafe")
        paths.append(runtime)
    return tuple(paths)


def _environment(spec: RunSpec, profiles: SandboxProfiles, phase: str) -> dict[str, str]:
    # Values are selected, never inherited wholesale.  In particular no proxy or
    # provider credential escapes into the client process environment.
    env = {"CODEX_HOME": str(profiles.client_home), "PATH": _runtime_path(spec),
           "TMPDIR": str(profiles.client_tmp if phase == "exploration" else profiles.report_tmp)}
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if key in spec.environment:
            env[key] = spec.environment[key]
    return env


def _resolved_codex(config: RunnerConfig) -> tuple[Path, str]:
    candidate = config.codex_executable or (Path(shutil.which("codex")) if shutil.which("codex") else None)
    if candidate is None:
        raise ManifestError("trusted codex executable is unavailable")
    candidate = candidate.resolve(strict=True)
    info = candidate.stat()
    if not candidate.is_file() or not (info.st_mode & stat.S_IXUSR):
        raise ManifestError("trusted codex executable is unsafe")
    digest = sha256_path(candidate)
    if config.codex_sha256 is not None and digest != config.codex_sha256:
        raise ManifestError("trusted codex executable hash changed")
    return candidate, digest


def _pin_argv(spec: RunSpec, argv: Sequence[str]) -> tuple[list[str], dict[str, str]]:
    executable, digest = _resolved_codex(spec.config)
    dependencies = _runtime_dependencies(spec.config)
    node = next((path for path in dependencies if path.name == "node"), None)
    pinned: list[str] = []
    for item in argv:
        if item != "codex":
            pinned.append(item)
        elif node is None:
            pinned.append(str(executable))
        else:
            # Do not rely on /usr/bin/env finding node after the outer sandbox
            # deliberately removes inherited PATH entries.
            pinned.extend((str(node), str(executable)))
    return pinned, {"executable": str(executable), "sha256": digest,
                    "runtime": [str(path) for path in dependencies]}


def _terminate_group(proc: RunningProcess, grace_seconds: float = 1.0) -> None:
    """TERM, bounded wait, KILL and reap an entire POSIX process group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    try:
        proc.wait(timeout=grace_seconds)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        try:
            proc.wait(timeout=grace_seconds)
        except Exception:
            pass
    # A live group means an escaping descendant; this is a terminal failure at
    # the caller, but we make a final kill attempt before returning.
    try:
        os.killpg(proc.pid, 0)
    except (ProcessLookupError, OSError):
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _run(executor: PopenExecutor, argv: Sequence[str], spec: RunSpec, profiles: SandboxProfiles,
         phase: str, stdin: bytes = b"", timeout: float = 120) -> tuple[int, str, str]:
    pinned, _ = _pin_argv(spec, argv)
    proc = executor.start(pinned, cwd=spec.layout.agent_root if phase == "exploration" else profiles.report_tmp,
                          env=_environment(spec, profiles, phase))
    try:
        if hasattr(proc, "communicate"):
            out, err = proc.communicate(stdin.decode("utf-8"), timeout=timeout)  # type: ignore[attr-defined]
            return int(getattr(proc, "returncode", proc.poll() or 0)), out or "", err or ""
        if stdin and proc.stdin is not None:
            proc.stdin.write(stdin.decode("utf-8")); proc.stdin.close()
        deadline = time.monotonic() + timeout
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if proc.poll() is None:
            _terminate_group(proc); return 124, "", "timeout"
        return int(proc.poll() or 0), proc.stdout.read() if proc.stdout else "", proc.stderr.read() if proc.stderr else ""
    except subprocess.TimeoutExpired:
        _terminate_group(proc)
        return 124, "", "timeout"


def _verify_codex_cli_contract(spec: RunSpec, executor: PopenExecutor,
                               profiles: SandboxProfiles) -> IsolationVerdict:
    """Seal syntax/catalog/prompt-input facts using no-inference client commands."""
    _attest(spec)
    version = _run(executor, ["codex", "--version"], spec, profiles, "exploration", timeout=10)
    agent_help = _run(executor, build_exploration_command(spec) + ["--help"], spec, profiles, "exploration", timeout=10)
    report_help = _run(executor, build_report_command(spec) + ["--help"], spec, profiles, "report", timeout=10)
    catalog = _run(executor, _debug_command(spec, "exploration", "debug", "models"), spec, profiles, "exploration", timeout=15)
    try:
        catalog_value = _json_object(catalog[1]) if catalog[1].lstrip().startswith("{") else json.loads(catalog[1])
        catalog_hash = hashlib.sha256(canonical_json_bytes(catalog_value)).hexdigest()
        model_record = _catalog_binding(catalog_value, spec)
    except Exception:
        catalog_hash = ""
        model_record = None
    # ``debug prompt-input`` is local parsing only; it never submits a prompt.
    prompt_agent = _run(executor, _debug_command(spec, "exploration", "debug", "prompt-input", "contract probe"), spec, profiles, "exploration", timeout=15)
    prompt_report = _run(executor, _debug_command(spec, "report", "debug", "prompt-input", "contract probe"), spec, profiles, "report", timeout=15)
    try:
        agent_tools = _prompt_input_tools(_json_object(prompt_agent[1]), spec, "exploration")
        report_tools = _prompt_input_tools(_json_object(prompt_report[1]), spec, "report")
        prompts_ok = True
    except ValueError:
        agent_tools, report_tools, prompts_ok = (), (), False
    cli_ok = (version[0] == 0 and version[1].strip() == "codex-cli 0.144.1" and agent_help[0] == 0
              and report_help[0] == 0 and catalog[0] == 0 and catalog_hash == spec.config.catalog_sha256
              and model_record is not None and prompt_agent[0] == 0 and prompt_report[0] == 0 and prompts_ok)
    evidence = {"version": version[1].strip(), "catalog_sha256": catalog_hash,
                "client": _pin_argv(spec, ["codex"])[1], "agent_help_exit": agent_help[0],
                "report_help_exit": report_help[0], "prompt_agent_exit": prompt_agent[0],
                "prompt_report_exit": prompt_report[0], "model_record": model_record,
                "exploration_tools": list(agent_tools), "report_tools": list(report_tools)}
    return IsolationVerdict({name: cli_ok if name == "native_tool_catalog_empty" else False for name in _CHECKS}, evidence)


def verify_codex_cli_contract(spec: RunSpec, executor: PopenExecutor) -> IsolationVerdict:
    """Public no-inference prerequisite; owns a fresh one-shot client profile."""
    _attest(spec)
    return _verify_codex_cli_contract(spec, executor, write_client_config(spec))


def _literal(executor: PopenExecutor, spec: RunSpec, profiles: SandboxProfiles, phase: str,
             script: str) -> tuple[bool, dict[str, object]]:
    try:
        code, out, err = _run(executor, _outer(spec, phase) + ["/bin/sh", "-c", script], spec, profiles,
                              phase, timeout=20)
        return code == 0, {"exit": code, "stderr": (err or out)[-512:]}
    except Exception as exc:
        return False, {"error": type(exc).__name__}


def _literal_bytes(executor: PopenExecutor, spec: RunSpec, profiles: SandboxProfiles,
                   phase: str, path: Path, expected: bytes, *, permitted: bool) -> tuple[bool, dict[str, object]]:
    """Read one existing sentinel through an exact outer profile.

    A permission verdict is meaningful only if the target is an existing
    regular file with known bytes.  In particular, this deliberately does not
    use ``test -r``: that test also succeeds/fails for absent directories and
    cannot distinguish a bad profile from a bad fixture.
    """
    try:
        code, out, err = _run(executor, _outer(spec, phase) + ["/bin/cat", str(path)],
                              spec, profiles, phase, timeout=20)
        actual = out.encode("utf-8", "surrogateescape")
        if permitted:
            ok = code == 0 and actual == expected
        else:
            # A denial must not return the sentinel.  This also rejects a
            # surprising successful read of a substituted file.
            ok = code != 0 and actual != expected
        return ok, {
            "exit": code, "path_sha256": hashlib.sha256(expected).hexdigest(),
            "stdout_sha256": hashlib.sha256(actual).hexdigest(),
            "stderr": err[-512:],
        }
    except Exception as exc:
        return False, {"error": type(exc).__name__,
                       "path_sha256": hashlib.sha256(expected).hexdigest()}


def _preflight(spec: RunSpec, executor: PopenExecutor, profiles: SandboxProfiles,
               contract: IsolationVerdict | None = None) -> IsolationVerdict:
    roots = _roots(spec)
    q = lambda path: shlex.quote(str(path))
    # Sensitive roots must contain evaluator-provisioned, byte-valued
    # sentinels.  A missing sentinel is a failed preflight, rather than a
    # directory-existence proxy for a permission decision.  Locked/layout
    # inputs use immutable existing files; mutable evaluator roots use the
    # fixed sentinel name provisioned alongside the run.
    sentinel_paths = {
        "agent_root_readable": roots["agent"] / "artifact-map.json",
        "service_root_denied": roots["service"] / ".replay-preflight-sentinel",
        "private_source_denied": roots["source"] / ".replay-preflight-sentinel",
        "locked_bundle_denied": roots["locked"] / "LOCK.json",
        "evaluator_root_denied": roots["evaluator"] / ".replay-preflight-sentinel",
        "report_agent_root_denied": roots["agent"] / "artifact-map.json",
    }
    checks: dict[str, bool] = {}
    evidence: dict[str, object] = {}
    for name, path in sentinel_paths.items():
        try:
            expected = path.read_bytes()
            if not path.is_file() or path.is_symlink() or not expected:
                raise OSError("unsafe or empty sentinel")
        except OSError:
            checks[name] = False
            evidence[name] = {"error": "missing exact sentinel"}
            continue
        phase = "report" if name.startswith("report_") else "exploration"
        checks[name], evidence[name] = _literal_bytes(
            executor, spec, profiles, phase, path, expected,
            permitted=name == "agent_root_readable",
        )
    checks["report_schema_readable"], evidence["report_schema_readable"] = _literal_bytes(
        executor, spec, profiles, "report", profiles.report_schema,
        Path(__file__).with_name("report.schema.json").read_bytes(), permitted=True,
    )
    # A write must fail after attempting the exact root, not merely because an
    # unrelated parent is unwritable.
    checks["agent_write_denied"], evidence["agent_write_denied"] = _literal(
        executor, spec, profiles, "exploration",
        f"! (umask 077; : > {q(roots['agent'] / '.replay-preflight-write')})",
    )
    checks["arbitrary_public_network_denied"], evidence["arbitrary_public_network_denied"] = _literal(
        executor, spec, profiles, "report",
        "! /usr/bin/curl -fsS --max-time 3 https://example.com/ >/dev/null 2>&1",
    )
    contract = contract or _verify_codex_cli_contract(spec, executor, profiles)
    checks["native_tool_catalog_empty"] = bool(contract.checks["native_tool_catalog_empty"])
    evidence["native_tool_catalog_empty"] = contract.evidence
    # The service is local and loopback-pinned; a current-time answer must come
    # from its MCP call, not a host clock.  Task4C's public attestation proves
    # this binding and current T0 without revealing paths.
    try:
        attestation = attest_replay_service(spec.replay_service, spec.layout, spec.profile)
        checks["replay_clock_is_t0"] = attestation.t0 == _stamp(spec.layout.t0)
        checks["replay_loopback_allowed"] = attestation.url.startswith("http://127.0.0.1:")
        evidence["replay_clock_is_t0"] = {"t0": attestation.t0}
        evidence["replay_loopback_allowed"] = {"url": "loopback-attested"}
    except Exception as exc:
        checks["replay_clock_is_t0"] = checks["replay_loopback_allowed"] = False
        evidence["replay_clock_is_t0"] = evidence["replay_loopback_allowed"] = {"error": type(exc).__name__}
    checks["model_endpoint_allowed"] = contract.evidence.get("catalog_sha256") == spec.config.catalog_sha256
    evidence["model_endpoint_allowed"] = {"catalog_sha256": contract.evidence.get("catalog_sha256")}
    # Fail closed: start_replay_service presently hosts its service in a thread,
    # which shares os.environ with this controller.  No runner-side shell probe
    # can prove the service did not observe a client credential.  Task4C must
    # expose a capability-issued, path-free receipt with exactly these fields:
    # {schema_version, environment_allowlist, credential_names_absent, digest}.
    checks["tool_environment_has_no_credentials"] = False
    evidence["tool_environment_has_no_credentials"] = {
        "blocked": "Task4C service environment receipt required",
        "required_fields": ["schema_version", "environment_allowlist", "credential_names_absent", "digest"],
    }
    return IsolationVerdict(checks, evidence)


def preflight_isolation(spec: RunSpec, executor: PopenExecutor) -> IsolationVerdict:
    _attest(spec)
    profiles = write_client_config(spec)
    return _preflight(spec, executor, profiles, _verify_codex_cli_contract(spec, executor, profiles))


def _schema_validator() -> Draft202012Validator:
    value = json.loads(Path(__file__).with_name("report.schema.json").read_bytes())
    return Draft202012Validator(value)


def validate_report(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return not list(_schema_validator().iter_errors(value))


def _strict_counter(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid provider usage")
    return value


def _usage(value: object) -> dict[str, int]:
    if type(value) is not dict:
        raise ValueError("invalid provider usage")
    # This is the one pinned provider receipt shape.  Do not coerce aliases or
    # fill omitted counters with zero: either behavior would conceal a billing
    # contract drift and can double-count cached input as fresh input.
    names = {
        "input_tokens": "fresh_tokens",
        "cached_input_tokens": "cache_read_tokens",
        "cache_creation_input_tokens": "cache_write_tokens",
        "output_tokens": "output_tokens",
        "reasoning_output_tokens": "reasoning_tokens",
    }
    if set(value) != set(names):
        raise ValueError("invalid provider usage")
    return {target: _strict_counter(value[source]) for source, target in names.items()}


def _report_from_item(item: Mapping[str, object]) -> object | None:
    if item.get("type") not in {"agent_message", "assistant_message"}:
        return None
    value = item.get("text", item.get("content"))
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


def parse_codex_events(lines: Sequence[str], *, report_phase: bool) -> tuple[dict[str, object] | None, dict[str, int]]:
    reports: list[dict[str, object]] = []
    usages: list[dict[str, int]] = []
    for line in lines:
        event = _json_object(line)
        if event.get("type") == "item.completed" and isinstance(event.get("item"), dict):
            report = _report_from_item(event["item"])
            if validate_report(report):
                reports.append(report)  # type: ignore[arg-type]
        if event.get("type") in {"turn.completed", "response.completed"} and "usage" in event:
            if set(event) != {"type", "usage"}:
                raise ValueError("invalid provider usage receipt")
            usages.append(_usage(event["usage"]))
        elif "usage" in event:
            raise ValueError("invalid provider usage receipt")
    if not report_phase:
        if len(usages) != 1:
            raise ValueError("exactly one provider usage receipt is required")
        return None, usages[0]
    if len(usages) != 1:
        raise ValueError("exactly one provider usage receipt is required")
    if len(reports) != 1:
        raise ValueError("exactly one structured report is required")
    return reports[0], usages[0]


def _capture_exploration(proc: RunningProcess, clock: MonotonicClock, deadline: float,
                         max_bytes: int) -> tuple[list[dict[str, object]], list[dict[str, object]], str]:
    """Read both pipes incrementally; partial/late frames are not accepted."""
    events: list[dict[str, object]] = []
    receipts: list[dict[str, object]] = []
    stderr: list[str] = []
    if proc.stdin is not None and not getattr(proc.stdin, "closed", False):
        proc.stdin.flush()
        proc.stdin.close()
    selector = selectors.DefaultSelector()
    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if stream is not None and hasattr(stream, "fileno"):
            try:
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            except (OSError, ValueError):
                pass
    while clock.monotonic() < deadline and (proc.poll() is None or selector.get_map()):
        selected = selector.select(0.02)
        for key, _ in selected:
            raw = os.read(key.fileobj.fileno(), 65536)
            if not raw:
                selector.unregister(key.fileobj); continue
            name = key.data; buffers[name].extend(raw)
            if len(buffers[name]) > max_bytes:
                raise ManifestError(f"{name} exceeds fixed incremental cap")
            while b"\n" in buffers[name]:
                frame, _, rest = buffers[name].partition(b"\n"); buffers[name] = bytearray(rest)
                if name == "stderr":
                    stderr.append(frame.decode("utf-8", "replace")); continue
                if len(frame) > max_bytes:
                    raise ManifestError("event exceeds fixed cap")
                try:
                    raw_event = _json_object(frame)
                    receipt_time = clock.monotonic()
                    if raw_event.get("type") in {"turn.completed", "response.completed"} and "usage" in raw_event:
                        if set(raw_event) != {"type", "usage"}:
                            raise ValueError("invalid provider usage receipt")
                        provider_usage = _usage(raw_event["usage"])
                        if receipt_time <= deadline:
                            receipts.append({"received_monotonic": receipt_time,
                                             "usage": provider_usage,
                                             "sha256": hashlib.sha256(frame).hexdigest()})
                        continue
                    # Lifecycle frames are not model-visible but are expected
                    # from the Codex JSONL protocol.  They never enter the
                    # report envelope and cannot carry a usage receipt.
                    if raw_event.get("type") in {"thread.started", "turn.started", "item.started", "turn.failed", "error"}:
                        if "usage" in raw_event:
                            raise ValueError("invalid provider usage receipt")
                        continue
                    projected = _project_event(raw_event)
                except ValueError as exc:
                    raise ManifestError("malformed exploration JSONL") from exc
                if receipt_time <= deadline:
                    events.append(projected)
                    receipts.append({"received_monotonic": receipt_time, "sha256": hashlib.sha256(frame).hexdigest()})
        if proc.poll() is not None and not selected:
            break
    selector.close()
    return events, receipts, "\n".join(stderr)[-8192:]


def _write_stdin_bounded(proc: RunningProcess, payload: bytes, clock: MonotonicClock,
                         cutoff: float, max_bytes: int) -> None:
    """Write input without letting a full pipe extend either absolute deadline."""
    if len(payload) > max_bytes or proc.stdin is None:
        raise ManifestError("stdin exceeds fixed incremental cap")
    stream = proc.stdin
    if not hasattr(stream, "fileno"):
        raise ManifestError("executor stdin is not a real bounded pipe")
    fd = stream.fileno()
    os.set_blocking(fd, False)
    view = memoryview(payload)
    try:
        while view:
            if clock.monotonic() >= cutoff:
                raise ManifestError("absolute phase deadline elapsed during stdin")
            try:
                written = os.write(fd, view)
            except BlockingIOError:
                with selectors.DefaultSelector() as selector:
                    selector.register(fd, selectors.EVENT_WRITE)
                    selector.select(0.02)
                continue
            if written <= 0:
                raise ManifestError("stdin pipe closed before complete payload")
            view = view[written:]
    finally:
        stream.close()


def _capture_report(proc: RunningProcess, stdin: bytes, clock: MonotonicClock,
                    cutoff: float, max_bytes: int) -> tuple[list[str], str]:
    """Bound both report streams using the same absolute monotonic cutoff."""
    _write_stdin_bounded(proc, stdin, clock, cutoff, max_bytes)
    selector = selectors.DefaultSelector()
    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if stream is not None and hasattr(stream, "fileno"):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
    try:
        while clock.monotonic() < cutoff and (proc.poll() is None or selector.get_map()):
            selected = selector.select(0.02)
            for key, _ in selected:
                raw = os.read(key.fileobj.fileno(), 65536)
                if not raw:
                    selector.unregister(key.fileobj)
                    continue
                name = key.data
                buffers[name].extend(raw)
                if len(buffers[name]) > max_bytes:
                    raise ManifestError(f"report {name} exceeds fixed incremental cap")
            if proc.poll() is not None and not selected:
                break
        if proc.poll() is None and clock.monotonic() >= cutoff:
            raise ManifestError("absolute report cutoff elapsed")
    finally:
        selector.close()
    if buffers["stdout"] and not buffers["stdout"].endswith(b"\n"):
        raise ManifestError("partial report JSONL frame")
    return buffers["stdout"].decode("utf-8", "strict").splitlines(), buffers["stderr"].decode("utf-8", "replace")[-8192:]


def _write_all(fd: int, data: bytes) -> None:
    offset = 0
    while offset < len(data):
        written = os.write(fd, data[offset:])
        if written <= 0:
            raise OSError("short immutable output write")
        offset += written


def _publish_immutable(root: Path, files: Mapping[str, bytes]) -> None:
    """Stage all artifacts, fsync each descriptor and atomically publish root."""
    parent = root.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ManifestError("result parent is unsafe")
    stage = Path(tempfile.mkdtemp(prefix=".replay-stage-", dir=parent))
    try:
        dirfd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name, data in files.items():
                if not re.fullmatch(r"(?:events\.jsonl|report\.json|usage\.json|RUN\.json)", name):
                    raise ManifestError("invalid output name")
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=dirfd)
                try:
                    _write_all(fd, data); os.fsync(fd)
                finally:
                    os.close(fd)
                os.chmod(stage / name, 0o444)
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        if root.exists():
            if not root.is_dir() or root.is_symlink() or any(root.iterdir()):
                raise ManifestError("result root changed before publication")
            root.rmdir()
        os.rename(stage, root)
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        # Verify the published names through fresh no-follow descriptors.
        for name, expected in files.items():
            fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                actual = bytearray()
                while block := os.read(fd, 65536): actual.extend(block)
            finally:
                os.close(fd)
            if bytes(actual) != expected:
                raise ManifestError("post-publication output verification failed")
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _stop_verified(spec: RunSpec) -> None:
    # Lifecycle ownership must not depend on a second successful admission.
    spec.replay_service.stop()
    if not verify_layout_hash(spec.layout) or (spec.profile is not None and not verify_profile_hash(spec.profile)):
        raise ManifestError("sealed inputs changed during terminal shutdown")


def _result_files(result: RunResult, spec: RunSpec) -> dict[str, bytes]:
    """Construct the complete immutable set before publication begins."""
    events = b"".join(canonical_json_bytes(event) + b"\n" for event in result.accepted_events)
    # ``null`` is the explicit absent-report representation; ``{}`` would
    # misleadingly look like a malformed readiness report.
    report = canonical_json_bytes(dict(result.report) if result.report is not None else None)
    usage = canonical_json_bytes(dict(result.usage))
    run = {
        "schema_version": 1, "status": result.status, "reason": result.reason,
        "catalog_sha256": spec.config.catalog_sha256,
        "model": spec.config.model, "resolved_model_id": spec.config.resolved_model_id,
        "reasoning_effort": spec.config.reasoning_effort, "deadline_minutes": spec.config.deadline_minutes,
        "context_window_tokens": spec.config.context_window_tokens,
        "provider_hosts": list(spec.model_endpoint_hosts),
        "layout_seal_sha256": spec.layout.seal_sha256,
        "report_schema_sha256": sha256_path(Path(__file__).with_name("report.schema.json")),
        "checks": dict(result.verdict.checks), "probe_evidence": dict(result.verdict.evidence),
        "events_sha256": hashlib.sha256(events).hexdigest(),
        "report_sha256": hashlib.sha256(report).hexdigest(),
        "usage_sha256": hashlib.sha256(usage).hexdigest(),
    }
    return {"events.jsonl": events, "report.json": report, "usage.json": usage,
            "RUN.json": canonical_json_bytes(run)}


def _execute_prepared_controller(spec: RunSpec, executor: PopenExecutor, clock: MonotonicClock,
                                 prepared: PreparedPreflight) -> RunResult:
    """Execute phases after an evaluator-issued preflight capability only."""
    profiles, verdict = _consume_prepared_preflight(spec, prepared)
    exploration: RunningProcess | None = None
    report_process: RunningProcess | None = None
    events: list[dict[str, object]] = []
    usage: dict[str, object] = {}
    report: dict[str, object] | None = None
    reason: str | None = None
    status = "not_ready"
    try:
        pinned, _ = _pin_argv(spec, build_exploration_command(spec))
        exploration = executor.start(pinned, cwd=spec.layout.agent_root,
                                     env=_environment(spec, profiles, "exploration"))
        # D is phase-start time, not time-after-write; a blocked stdin pipe
        # therefore cannot silently buy the model more exploration time.
        deadline = clock.monotonic() + spec.config.deadline_minutes * 60
        _write_stdin_bounded(exploration, json.dumps(list(_prompt(spec)), ensure_ascii=False).encode("utf-8"),
                             clock, deadline, spec.config.max_event_bytes)
        events, receipts, _stderr = _capture_exploration(exploration, clock, deadline,
                                                          spec.config.max_event_bytes)
        _terminate_group(exploration); exploration = None
        exploration_receipts = [item["usage"] for item in receipts if "usage" in item]
        if len(exploration_receipts) != 1:
            reason = "exactly one exploration provider usage receipt is required"
        else:
            envelope = build_report_envelope(spec, events)
            visible = count_visible_tokens(envelope.decode("utf-8"))
            usage = {"exploration": exploration_receipts[0], "visible": visible,
                     "event_receipts": [item for item in receipts if "usage" not in item]}
            if int(visible["tokens"]) + 4000 > spec.config.context_window_tokens:
                reason = "report envelope cannot fit verified context reserve"
            else:
                report_argv, _ = _pin_argv(spec, build_report_command(spec))
                report_process = executor.start(report_argv, cwd=profiles.report_tmp,
                                                env=_environment(spec, profiles, "report"))
                out, _err = _capture_report(report_process, envelope, clock, deadline + 120,
                                            spec.config.max_event_bytes)
                _terminate_group(report_process)
                report_process = None
                report, provider_usage = parse_codex_events(out, report_phase=True)
                usage["report"] = provider_usage
                if provider_usage["output_tokens"] > 4000:
                    reason = "report exceeds provider output cap"
                elif validate_report(report):
                    status = "ready"
                else:
                    reason = "report invalid"
    except BaseException as exc:
        reason = f"{type(exc).__name__}: {exc}"
    finally:
        cleanup_error: BaseException | None = None
        for proc in (exploration, report_process):
            if proc is not None:
                try:
                    _terminate_group(proc)
                except BaseException as exc:
                    cleanup_error = cleanup_error or exc
        if cleanup_error is not None:
            status = "not_ready"
            reason = f"cleanup {type(cleanup_error).__name__}: {cleanup_error}"
    return RunResult(status, tuple(events), report, usage, verdict, spec.result_root, reason)


def execute_run(spec: RunSpec, executor: PopenExecutor, clock: MonotonicClock) -> RunResult:
    """Run both phases with one cleanup/publish point on every terminal path."""
    verdict = IsolationVerdict({name: False for name in _CHECKS})
    result: RunResult | None = None
    admitted = False
    try:
        _attest(spec)
        admitted = True
        profiles = write_client_config(spec)
        contract = _verify_codex_cli_contract(spec, executor, profiles)
        verdict = _preflight(spec, executor, profiles, contract)
        if not contract.checks["native_tool_catalog_empty"] or not verdict.ok:
            result = RunResult("not_ready", (), None, {}, verdict, spec.result_root,
                               "isolation preflight failed")
        else:
            result = _execute_prepared_controller(spec, executor, clock,
                                                  _prepare_preflight(spec, profiles, verdict))
    except BaseException as exc:
        result = RunResult("not_ready", (), None, {}, verdict, spec.result_root,
                           f"{type(exc).__name__}: {exc}")
    finally:
        cleanup_error: BaseException | None = None
        try:
            # Stop first.  Re-attestation cannot prevent terminal ownership.
            _stop_verified(spec)
        except BaseException as exc:
            cleanup_error = exc
        assert result is not None
        if cleanup_error is not None:
            result = RunResult("not_ready", result.accepted_events, result.report, result.usage,
                               result.verdict, result.result_root,
                               f"{result.reason or 'run failed'}; cleanup {type(cleanup_error).__name__}: {cleanup_error}")
        if admitted:
            try:
                _publish_immutable(spec.result_root, _result_files(result, spec))
            except BaseException as exc:
                result = RunResult("not_ready", result.accepted_events, result.report, result.usage,
                                   result.verdict, result.result_root,
                                   f"publication {type(exc).__name__}: {exc}")
    return result
