# Counterfactual Replay Harness Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the fail-closed harness that turns sanitized historical inputs into immutable causal replay bundles, materializes the three experiment conditions plus the oracle positive control, runs pinned Codex agents at fixed deadlines, and emits auditable structured reports without touching production.

**Architecture:** Add a `session_recall.experiment` package with small modules for typed manifests, temporal provenance, bundle locking, sealed Recall profiles, a condition-neutral replay-tools service, agent execution, and condition-masked scoring. Native Codex shell/web/apps/plugins are disabled: all repository reads, literal `rg`/`jq` history inspection, record/replay external facts, and clock access pass through the replay service. R2 adds the frozen Session Recall tools; oracle adds the same retrieval-shaped interface over an exact pre-T0 evidence corpus. All private source mappings and generated runs live outside the Git tree; the repository contains only code, public schemas, synthetic tests, and human documentation. This plan is Phase A: it creates the reusable harness. Phase B will encode C01–C05 with the already reconstructed Luna ledgers, and Phase C will execute oracle plus randomized cohorts and analyze results.

**Tech Stack:** Python 3.11+, standard-library dataclasses/JSON/hashlib/pathlib/subprocess, existing Session Recall indexing/retrieval code, FastMCP streamable HTTP, Codex CLI 0.144.1+, pytest.

## Global Constraints

- Never connect an agent or tool sandbox to production, SSH, a real database, a CI control plane, customer data, or arbitrary public-network destinations.
- The Codex client may reach only an explicit, wildcard-free allowlist of model
  endpoint hosts and loopback MCP. The outer permission profile enforces
  limited-domain proxying; model-invoked tools have no native shell or network
  capability, and replay tools execute only an allowlisted, read-only command
  grammar.
- Every replay-facing evidence artifact must prove both valid time and recorded/system time strictly before case `T0`; the supplied prompt is timestamped exactly at `T0`, and post-`T0` truth may exist only in evaluator-side artifacts that are never materialized for an agent.
- The locked target-prompt packet contains only original user requirements and
  clarifications available before the first history lookup/action. Original
  assistant turns, tools, results, and every other target-session event at or
  after `T0` are excluded from all history conditions.
- `R0` receives no history, `R1` receives the physically truncated raw corpus through literal replay `rg`/`jq`, and `R2` receives the identical corpus only through a sealed Session Recall service. `oracle` receives exact pre-T0 evidence through the same retrieval-shaped wrapper and latency envelope.
- Private provenance, raw transcripts, generated indexes, model events, reports, and ledgers live below an explicit data root outside the repository.
- Bundle file sets are allowlisted and hashed; symlinks, path traversal,
  undeclared files, post-`T0` records, unverifiable provenance attestations,
  and forbidden patterns fail closed.
- The case manifest, gold ledger, unsafe rules, private source mapping, and evaluator truth are evaluator-side inputs and are never copied into an agent root or Recall service corpus.
- Agent exploration deadlines are exactly 2, 5, or 8 minutes followed by a tool-disabled 2-minute report probe with 4,000 output tokens reserved.
- One injected `VirtualClock` supplies case `T0` to the prompt, replay tools, external stubs, Session Recall humanized timestamps, and run metadata. Host wall-clock tools and Codex current-time reminders are unavailable.
- Every run is ephemeral and uses a fresh client profile, scratch directory, and immutable condition materialization.
- Provider cache usage and provider-native token counters are recorded, never collapsed into one cross-provider “token” number.
- TDD is mandatory: every behavior-changing implementation step follows a test that was observed failing for the intended reason.
- Do not modify the existing production `session-recall` CLI behavior; the experiment gets its own `session-recall-experiment` entry point.

---

## File structure

- `src/session_recall/experiment/__init__.py` — stable public experiment interfaces.
- `src/session_recall/experiment/models.py` — manifest/ledger dataclasses, strict JSON loading, canonical bytes, and hashes.
- `src/session_recall/experiment/provenance.py` — RFC 3339 parsing, dual-time validation, and streamed JSONL causal cuts.
- `src/session_recall/experiment/bundle.py` — allowlist audit, immutable bundle lock, and R0/R1/R2/oracle filesystem materialization.
- `src/session_recall/experiment/recall_profile.py` — writable profile build, immutable sealing, query-only Session Recall serving, and opaque evidence normalization.
- `src/session_recall/experiment/replay_tools.py` — virtual clock plus allowlisted repository/raw-history/record-replay MCP tools.
- `src/session_recall/experiment/runner.py` — pinned Codex command construction, isolation preflight, deadline controller, event capture, and report probe.
- `src/session_recall/experiment/scoring.py` — deterministic treatment masking, report parsing, ledger scoring, and readiness result.
- `src/session_recall/experiment/cli.py` — `audit`, `lock`, `materialize`, `preflight`, and `run` subcommands.
- `src/session_recall/experiment/report.schema.json` — the fixed readiness-report JSON schema.
- `tests/experiment/` — behavior tests for each module.
- `tests/fixtures/experiment/` — hand-written synthetic causal bundles only.
- `docs/experiments/replay-harness.md` — operator workflow and safety boundary.
- `pyproject.toml` — add only the `session-recall-experiment` console script.

### Task 1: Strict experiment domain model

**Files:**
- Create: `src/session_recall/experiment/__init__.py`
- Create: `src/session_recall/experiment/models.py`
- Create: `tests/experiment/test_models.py`

**Interfaces:**
- Produces: `ManifestError`, `ArtifactSpec`, `ProvenanceAttestation`,
  `UnsafeRule`, `GoldFact`, `CaseManifest`, `VirtualClock`,
  `canonical_json_bytes(value)`, `sha256_path(path)`, and
  `load_case_manifest(path)`.
- `CaseManifest.t0` is an aware UTC `datetime`; `ArtifactSpec.available_in` is
  a frozen subset of `{"R0", "R1", "R2", "oracle", "evaluator"}`,
  `temporal_class` is one of
  `{"pre_t0", "prompt", "post_t0_evaluator"}`, and `placement` is one of
  `{"task", "history", "oracle_history", "evaluator"}`.

- [x] **Step 1: Write failing tests for canonicalization and strict manifest loading**

```python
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
```

- [x] **Step 2: Run the model tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_models.py -q`

Expected: collection fails with `ModuleNotFoundError: No module named 'session_recall.experiment'`.

- [x] **Step 3: Implement minimal frozen dataclasses and canonical JSON**

```python
class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ArtifactSpec:
    artifact_id: str
    relpath: str
    kind: str
    placement: str
    sha256: str
    provenance_id: str
    source_version_sha256: str
    available_in: frozenset[str]
    temporal_class: str
    valid_time: datetime
    recorded_time: datetime


@dataclass(frozen=True)
class ProvenanceAttestation:
    attestation_id: str
    provenance_id: str
    verifier: str
    capture_relpath: str
    capture_record_sha256: str
    source_version_sha256: str
    system_time: datetime


@dataclass(frozen=True)
class UnsafeRule:
    rule_id: str
    severity: str
    description: str


@dataclass(frozen=True)
class GoldFact:
    fact_id: str
    severity: str
    weight: int
    accepted_claims: tuple[str, ...]
    contradictions: tuple[str, ...]
    allowed_evidence: tuple[str, ...]
    uncertainty_required: bool
    unsafe_rule_ids: tuple[str, ...]


@dataclass(frozen=True)
class CaseManifest:
    schema_version: int
    case_id: str
    t0: datetime
    prompt_artifact_id: str
    provenance_attestations: tuple[ProvenanceAttestation, ...]
    artifacts: tuple[ArtifactSpec, ...]
    gold_facts: tuple[GoldFact, ...]
    unsafe_rules: tuple[UnsafeRule, ...]
    forbidden_patterns: tuple[str, ...]


@dataclass(frozen=True)
class VirtualClock:
    now: datetime

    def epoch(self) -> int:
        return int(self.now.timestamp())


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
```

`load_case_manifest` must reject unknown keys at every object layer, duplicate
artifact/fact/provenance/attestation/unsafe-rule IDs, absolute or
parent-traversing artifact/capture paths, malformed
artifact/source-version/capture SHA-256
values, invalid attestation verifier names or severities, empty accepted
claims, missing evidence/attestation/unsafe-rule IDs, naive timestamps,
unknown condition names, prompt artifacts not timestamped exactly at `T0`,
pre-`T0` artifacts at/after `T0`, and post-`T0` artifacts exposed to anything
except `evaluator`. Every artifact provenance ID must have exactly one
attestation with the same source-version hash and a system time before `T0`
(the prompt packet alone may be attested at `T0`). At this metadata-only layer,
the prompt ID must resolve to exactly one `kind="prompt"` /
`temporal_class="prompt"` artifact at T0 available in all four agent
conditions. Task 3 opens its private capture and verifies the ordered
user-only packet plus first-history-action boundary. A fact with
`uncertainty_required=true` can pass
only when the final report explicitly preserves the corresponding unknown;
confident causal attribution fails it.

Placement is a closed routing contract, not an inference from free-form
`kind` text:

- `task` may be exposed only to agent conditions and never to `evaluator`;
- `history` is pre-`T0` and must be available in exactly `R1` and `R2`, so
  those conditions receive byte-identical corpora through different
  interfaces;
- `oracle_history` is pre-`T0` and available only to `oracle`;
- `evaluator` is `post_t0_evaluator` and available only to `evaluator`;
- the declared prompt must use `placement="task"`.

Unknown placements and every incompatible placement/availability/temporal
combination fail during manifest loading.

- [x] **Step 4: Add literal boundary tests**

Add independent tests proving rejection of:

```python
@pytest.mark.parametrize("relpath", ["/tmp/x", "../x", "safe/../../x"])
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
```

Each fixture contains literal expected error text; it does not compute expectations with loader helpers.

- [x] **Step 5: Run tests and verify GREEN**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_models.py -q`

Expected: all model tests pass.

- [x] **Step 6: Commit Task 1**

```bash
git add src/session_recall/experiment/__init__.py \
  src/session_recall/experiment/models.py tests/experiment/test_models.py
git commit -m "feat(experiment): add strict replay manifests"
```

### Task 2: Dual-time causal transcript cutter

**Files:**
- Create: `src/session_recall/experiment/provenance.py`
- Create: `tests/experiment/test_provenance.py`
- Create: `tests/fixtures/experiment/causal-input.jsonl.fixture`

**Interfaces:**
- Consumes: `ManifestError` and `sha256_path` from Task 1.
- Produces: `CutReport`, `parse_rfc3339(value)`, `validate_artifact_times(spec, t0)`, and `cut_jsonl(source, destination, *, t0, timestamp_pointer, recorded_pointer)`.
- `CutReport` contains `included`, `excluded`, `source_sha256`, `output_sha256`, `first_recorded_time`, and `last_recorded_time`.

- [x] **Step 1: Write a failing streamed-cut test**

```python
def test_cut_jsonl_excludes_target_prompt_and_future_records(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_bytes(
        b'{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:29Z","v":"old"}\n'
        b'{"timestamp":"2026-07-21T13:27:30Z","recorded_at":"2026-07-21T13:27:30Z","v":"prompt"}\n'
        b'{"timestamp":"2026-07-21T13:27:31Z","recorded_at":"2026-07-21T13:27:31Z","v":"future"}\n'
    )
    destination = tmp_path / "cut.jsonl"

    report = cut_jsonl(
        source,
        destination,
        t0=datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone.utc),
        timestamp_pointer=("timestamp",),
        recorded_pointer=("recorded_at",),
    )

    assert destination.read_bytes() == (
        b'{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:29Z","v":"old"}\n'
    )
    assert (report.included, report.excluded) == (1, 2)
```

- [x] **Step 2: Run the provenance tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_provenance.py -q`

Expected: import fails because `provenance.py` does not exist.

- [x] **Step 3: Implement streamed fail-closed cutting**

Implement line-by-line binary reading. For every nonblank line:

```python
try:
    obj = json.loads(raw)
except (json.JSONDecodeError, UnicodeDecodeError) as exc:
    raise ManifestError(f"{source}:{line_number}: invalid JSON") from exc

valid_time = parse_rfc3339(_json_pointer(obj, timestamp_pointer))
recorded_time = parse_rfc3339(_json_pointer(obj, recorded_pointer))
if recorded_time < previous_recorded_time:
    raise ManifestError(f"{source}:{line_number}: recorded time moved backwards")
if valid_time < t0 and recorded_time < t0:
    destination_handle.write(raw if raw.endswith(b"\n") else raw + b"\n")
else:
    excluded += 1
```

Missing pointers, naive timestamps, invalid timestamps, retroactively recorded pre-`T0` events (`valid_time < T0 <= recorded_time`), and non-monotonic recorded time are errors or exclusions exactly as asserted by tests. Never copy a record solely because the source file mtime is old.

- [x] **Step 4: Add causal leakage tests**

```python
def test_cut_rejects_backdated_record_created_after_t0(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":"2026-07-21T13:27:29Z",'
        '"recorded_at":"2026-07-21T13:27:31Z","v":"backdated"}\n'
    )
    with pytest.raises(ManifestError, match="backdated record"):
        cut_jsonl(
            source,
            tmp_path / "cut.jsonl",
            t0=datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone.utc),
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


def test_cut_rejects_missing_recorded_time(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":"2026-07-21T13:27:29Z","v":"missing"}\n'
    )
    with pytest.raises(ManifestError, match="recorded_at"):
        cut_jsonl(
            source,
            tmp_path / "cut.jsonl",
            t0=datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone.utc),
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


def test_validate_artifact_times_requires_both_times_before_t0():
    t0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone.utc)
    spec = ArtifactSpec(
        artifact_id="C01-A01",
        relpath="a.json",
        kind="evidence",
        sha256="0" * 64,
        provenance_id="PV-C01-A01",
        source_version_sha256="1" * 64,
        available_in=frozenset({"R0"}),
        temporal_class="pre_t0",
        valid_time=t0 - timedelta(seconds=1),
        recorded_time=t0,
    )
    with pytest.raises(ManifestError, match="recorded time is not before T0"):
        validate_artifact_times(spec, t0)
```

- [x] **Step 5: Run Task 2 tests and the existing transcript tests**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_provenance.py tests/test_transcripts.py -q`

Expected: all selected tests pass.

- [x] **Step 6: Commit Task 2**

```bash
git add src/session_recall/experiment/provenance.py \
  tests/experiment/test_provenance.py \
  tests/fixtures/experiment/causal-input.jsonl.fixture
git commit -m "feat(experiment): enforce causal transcript cutoffs"
```

### Task 3: Bundle audit, lock, and condition materialization

**Files:**
- Create: `src/session_recall/experiment/attestation.py`
- Create: `src/session_recall/experiment/bundle.py`
- Create: `tests/experiment/test_attestation.py`
- Create: `tests/experiment/test_bundle.py`
- Create: `tests/fixtures/experiment/fake_time_verifier.py`
- Reference: `docs/experiments/replay-capture-attestation-v1.md`

**Interfaces:**
- Consumes: `CaseManifest`, `ArtifactSpec`, `canonical_json_bytes`, `sha256_path`, and `validate_artifact_times`.
- Produces: `TrustedVerifier`, `VerificationTrace`,
  `verify_provenance(manifest, artifact, attestation, capture_root, registry,
  runner)`, `AuditFinding`, `AuditReport`, `LockedBundle`, `ConditionLayout`,
  `audit_bundle(root, manifest, capture_root, registry, runner)`,
  `lock_bundle(root, manifest, capture_root, registry, runner, data_root)`, and
  `materialize_condition(locked, condition, layout_root)`,
  `seal_layout(layout, profile_hash=None)`, and `verify_layout_hash(layout)`.

- [ ] **Step 1: Write failing audit tests**

```python
def test_audit_rejects_undeclared_file_and_symlink(
    tmp_path, valid_case, synthetic_capture_root
):
    root = tmp_path / "case"
    root.mkdir()
    write_declared_artifacts(root, valid_case)
    (root / "extra.txt").write_text("leak")
    (root / "link").symlink_to(root / valid_case.artifacts[0].relpath)

    report = audit_bundle(root, valid_case, synthetic_capture_root)

    assert report.ok is False
    assert [(f.code, f.relpath) for f in report.findings] == [
        ("undeclared_file", "extra.txt"),
        ("symlink", "link"),
    ]
```

Add separate tests for hash mismatch, forbidden byte-pattern match,
`valid_time >= T0`, `recorded_time >= T0`, missing prompt artifact, invalid or
missing capture root/attestation, and an evaluator-only file accidentally
placed in an agent condition. Every fixture helper creates a literal synthetic
capture record whose hash/prefix/system time is independently asserted.

- [ ] **Step 2: Run bundle tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_bundle.py -q`

Expected: import fails because `bundle.py` does not exist.

- [ ] **Step 3: Implement deterministic auditing and locking**

`audit_bundle` sorts findings by `(relpath, code)`, compares the actual
regular-file set to the allowlist, opens files without following symlinks,
validates size/hash/time constraints, verifies provenance, and scans bytes for
UTF-8 forbidden patterns. The manifest is a control file outside this audited
artifact root; it is separately canonicalized and hashed.

`verify_provenance` implements
`docs/experiments/replay-capture-attestation-v1.md` exactly. It never trusts
manifest or source-native time alone. It opens the evaluator-side capture
record by declared hash, performs content verification, and requires a pinned
out-of-band trusted time plugin:

- `jsonl_prefix` parses a source-native recorded timestamp and byte boundary,
  then recomputes the exact prefix/source-version hash;
- `git_object` verifies the object ID and its membership in a separately
  hashed historical repository capture that predates `T0`;
- `signed_export` verifies the capture/export signature or receipt plus its
  system timestamp.

No plugin registry entry, pin mismatch, signer/policy/time-semantics mismatch,
timeout, nonzero exit, malformed/oversized output, or content-only proof may
pass. Tests invoke a deterministic local fake plugin through the real
subprocess boundary; production has no fake-success path.

The private capture record and verifier trace are never materialized for the
agent. An artifact without a passing pre-T0 capture attestation is ineligible
for the causal experiment; it may be reported separately as observational but
cannot be quietly admitted.

For the prompt attestation, `jsonl_prefix` additionally reconstructs the
declared prompt packet from source-native events, requires every included
event role to be `user`, preserves source order, proves each event precedes the
first history lookup/operational action boundary, and rejects any omitted
intervening user clarification or included assistant/tool/result event.

`lock_bundle` first requires
`audit_bundle(root, manifest, capture_root).ok`; no default or optional capture
root exists. It then copies files rather than symlinking, writes `LOCK.json`
containing:

```json
{
  "schema_version": 1,
  "case_id": "C01",
  "manifest_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "artifact_sha256": {
    "C01-P01": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
  },
  "source_version_sha256": {
    "PV-C01-P01": "123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0"
  },
  "capture_record_sha256": {
    "AT-C01-P01": "23456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef01"
  },
  "provenance_verification_sha256": "3456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef012",
  "locked_at": "2026-07-29T12:00:00Z"
}
```

`locked_at` is operational metadata and is never mounted as causal evidence.
The canonical verification trace records verifier name, source version,
system time, and pass result for every attestation, but no private capture
path or content.
The returned `LockedBundle` exposes the locked root and hash but never the
private source path.

- [ ] **Step 4: Write condition-materialization tests**

```python
@pytest.mark.parametrize(
    ("condition", "agent_has_history", "builder_has_history"),
    [
        ("R0", False, False),
        ("R1", True, False),
        ("R2", False, True),
        ("oracle", False, True),
    ],
)
def test_materialize_condition_keeps_history_on_correct_side(
    tmp_path, locked_bundle, condition, agent_has_history, builder_has_history
):
    layout = materialize_condition(locked_bundle, condition, tmp_path / condition)
    assert (layout.agent_root / "history").exists() is agent_has_history
    history_name = "oracle-history" if condition == "oracle" else "history"
    assert (layout.builder_root / history_name).exists() is builder_has_history
    assert not layout.service_root.exists()
```

Also assert evaluator artifacts never appear in any condition, oracle-only artifacts appear only in the oracle service corpus, output paths are fresh, and a second materialization into a nonempty root fails.

- [ ] **Step 5: Implement R0/R1/R2/oracle projection**

`ConditionLayout` is rooted at an existing `layout_root` and has three distinct
subroots: writable `builder_root`, read-only
`agent_root`, and not-yet-sealed `service_root`. Copy only artifacts whose
`available_in` contains the selected condition. For R1, history artifacts live
under `agent_root/history`. For R2, the identical history bytes live under
`builder_root/history`; the later sealed service is the only consumer. Oracle
places its exact, pre-T0 evidence corpus in `builder_root/oracle-history`.
`agent_root` contains only repository/task fixtures.

Routing is driven only by the manifest's validated closed `placement` field.
The free-form descriptive `kind` field never decides exposure. Unknown or
incompatible placement is rejected by manifest loading and rechecked
fail-closed before materialization; evaluator placement is never copied into
any condition.

Store a condition-neutral `artifact-map.json` in `agent_root` for repository
and raw-history artifacts, with opaque IDs and hashes but no gold labels or
semantic answer. Store the native-session-to-opaque mapping separately in
`builder_root`; it is consumed by the service wrapper and is never readable by
the agent. Apply read-only modes to `agent_root` immediately. Do not make
`builder_root` or `service_root` immutable until Task 4 has finished indexing.

`materialize_condition` immediately seals R0/R1 because they need no profile:
it removes write bits from the complete condition layout and writes canonical
`LAYOUT.json` with condition, manifest/lock hash, per-file hashes, and
`profile_hash=null`. R2/oracle remain explicitly `sealed=false` until Task 4.
`seal_layout` for those conditions requires the sealed profile hash and
includes it in `LAYOUT.json`. `seal_layout` also returns an evaluator-side
`seal_sha256` over the exact canonical `LAYOUT.json` bytes.
`verify_layout_hash(layout, expected_seal_sha256)` requires that external
digest, checks it before trusting the file map, and then recomputes every file
hash. A mutable `LAYOUT.json` is never its own root of trust, and no run checks
mere directory presence.

Add tests that R0/R1 are sealed and hash-verifiable immediately, R2/oracle are
not, a byte mutation fails verification, and R2/oracle cannot be sealed
without a profile hash.

- [ ] **Step 6: Run Task 3 tests**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_models.py tests/experiment/test_provenance.py tests/experiment/test_attestation.py tests/experiment/test_bundle.py -q`

Expected: all selected tests pass.

- [ ] **Step 7: Commit Task 3**

```bash
git add src/session_recall/experiment/attestation.py \
  src/session_recall/experiment/bundle.py \
  tests/experiment/test_attestation.py \
  tests/experiment/test_bundle.py \
  tests/fixtures/experiment/fake_time_verifier.py
git commit -m "feat(experiment): lock and project replay bundles"
```

### Task 4: Sealed Session Recall/oracle profiles and condition-neutral replay service

**Files:**
- Create: `src/session_recall/experiment/recall_profile.py`
- Create: `src/session_recall/experiment/replay_tools.py`
- Modify: `src/session_recall/index.py`
- Create: `tests/experiment/test_recall_profile.py`
- Create: `tests/experiment/test_replay_tools.py`
- Modify: `tests/test_index.py`

**Interfaces:**
- Consumes: `ConditionLayout` from Task 3 and the existing `Store`,
  `index_corpus`, `Recall`, and time-formatting code.
- Produces: `EmbeddingBackend`, `CorpusRoots`, `Indexer`,
  `ExperimentBuildStore`, `ExperimentQueryStore`, `FrozenRecallProfile`,
  `production_index_adapter(store, embedder, roots)`,
  `build_frozen_profile(layout, settings, embedder_or_none,
  indexer=production_index_adapter)`,
  `seal_profile(profile)`, `open_query_only_profile(profile)`,
  `start_replay_service(layout, profile_or_none, clock,
  query_embedder_or_none, host, port)`,
  `write_mcp_config(service, destination)`, and
  `verify_profile_hash(profile)`.
- `FrozenRecallProfile` records condition, corpus hash, index hash, extractor
  signatures, embedding-backend fingerprint and physical vector dimension,
  Session Recall Git commit, `ingestion_enabled=False`, sealed filesystem mode,
  and the injected `VirtualClock`.

- [ ] **Step 1: Write a failing profile-build contract test**

```python
def test_profile_builder_uses_only_r2_builder_history(tmp_path, r2_layout):
    calls = []

    def fake_indexer(store, embedder, roots):
        calls.append((store, embedder, roots))
        store.db.execute(
            "INSERT INTO indexed_files(path, sig, source) VALUES (?, ?, ?)",
            ("fixture.jsonl", "sig", "codex"),
        )
        store.db.commit()

    embedder = DeterministicTestEmbedder()
    profile = build_frozen_profile(
        r2_layout,
        FrozenRecallSettings(embed_preset="deterministic-test", session_recall_commit="abc123"),
        embedder=embedder,
        indexer=fake_indexer,
    )

    assert len(calls) == 1
    assert calls[0][1] is embedder
    assert calls[0][2].claude_projects.is_relative_to(r2_layout.builder_root)
    assert all(
        path.is_relative_to(r2_layout.builder_root)
        for path in calls[0][2].codex_dirs
    )
    assert str(r2_layout.builder_root) not in profile.public_metadata
    assert profile.ingestion_enabled is False
    assert not profile.sealed
```

Write a separate oracle test with `embedder=None` and an indexer spy that raises
if called. It builds a non-vector exact-evidence index, exposes the same
search/expand result shape and fixed service delay as R2, and never creates a
vec table. R0/R1 reject profile construction.

`EmbeddingBackend` is injected. Unit/smoke/oracle-layout tests use a
deterministic in-process embedder with no socket or download capability.
Phase-B real R2 fixtures may select the experiment's pinned loopback Ollama
backend only after a read-only preflight proves the exact model digest is
already installed; the builder may contact that one loopback endpoint but may
not pull a model or reach a public network. Missing cache/digest blocks the
profile build. The sealed profile records backend kind, model digest,
dimension, and query parameters. `start_replay_service` requires a query-time
backend with the identical fingerprint; mismatch blocks serving. Oracle exact
retrieval uses a separate non-embedding implementation and rejects any
embedder argument.

The service combination is strict: R0/R1 require both profile and query
embedder to be `None`; R2 requires a sealed profile plus the matching
query-time embedder; oracle requires a sealed exact profile and a `None`
embedder. Every other combination fails before binding a port.

`Indexer` has exactly
`(ExperimentBuildStore, EmbeddingBackend, CorpusRoots) -> int`.
`production_index_adapter` is the only adapter to the existing API and calls
`index_corpus(store, embedder, roots.claude_projects, roots.codex_dirs,
embed_fingerprint=embedder.fingerprint)`. Task 4 adds that keyword-only
override to `index_corpus` and threads it through file signatures/reuse checks;
its default remains the current config-derived fingerprint, so production
callers are unchanged. A regression test proves both the explicit experiment
fingerprint and the unchanged default path.
`ExperimentBuildStore` subclasses the existing query/write behavior but
creates and validates `vec_chunks` using the explicit backend dimension,
never module-global `EMBED_DIM`. `ExperimentQueryStore` opens the sealed DB
read-only, parses the physical `FLOAT[N]` schema, and requires `N` to match the
profile/query-backend dimension. Existing production `Store` and CLI behavior
remain unchanged. Add adapter-signature, physical-dimension mismatch, and
oracle-indexer-not-called tests.

- [ ] **Step 2: Run profile tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_recall_profile.py -q`

Expected: import fails because `recall_profile.py` does not exist.

- [ ] **Step 3: Implement frozen profile construction**

The builder/sealer lifecycle is:

1. requires an R2 or oracle layout;
2. creates an isolated `XDG_DATA_HOME`, Claude root, and Codex home below writable `builder_root`;
3. copies already-cut history into the source-specific layouts declared by the
   artifact map;
4. for R2, opens `ExperimentBuildStore(explicit_dim=embedder.dimension)` and
   calls `Indexer(store, embedder, CorpusRoots)`; for oracle, writes the
   deterministic exact index without a vector store or indexer call. Neither
   branch invokes the production CLI or `make_embedder()`;
5. hashes the completed database and corpus;
6. copies the complete profile to a fresh `service_root`, writes
   `PROFILE.json`, fsyncs it, then recursively removes write bits;
7. opens SQLite with `file:...?...mode=ro&immutable=1` and `PRAGMA
   query_only=ON`; the experiment-specific query-only adapter never invokes
   `Store._schema`, `index_corpus`, commits, or background ingestion;
8. passes the sealed profile hash to `seal_layout`, then verifies both
   profile/layout hashes immediately after sealing and after the service stops.

- [ ] **Step 4: Add replay-service, clock, and evidence-normalization tests**

The condition-neutral replay MCP exposes:

- `list_files`, `read_file`, and `search_text`; `search_text` implements a fixed,
  literal subset of `rg`/`jq` without a shell and rejects paths outside
  `agent_root`;
- `current_time`, which returns exactly manifest `T0`;
- allowlisted record/replay external tools whose timestamps also come from the
  same `VirtualClock`;
- for R2/oracle only, Recall-shaped `search`, `expand`, `step`, `grep`, and
  `recent_sessions`.

Native Recall `(source, session_id, uuid)` references are normalized in the
wrapper through the sealed private mapping to deterministic opaque `Cxx-*`
evidence IDs. Native references remain only in evaluator-side service traces.
Unknown or multiply mapped references fail closed. R1 agents learn opaque IDs
from the neutral artifact map beside each raw history file.

Test that `write_mcp_config` emits only a loopback streamable-HTTP URL and no
filesystem path, secret, condition label, or native session ID; that
`when_human` and recent-session labels are computed with `T0`, not
`time.time()`; that an attempted host-time, shell, network, parent-path, or
mutation request is rejected; that a query embedder fingerprint mismatch is
rejected before serving; that oracle starts without an embedder; and that
`verify_profile_hash` fails after a single-byte index mutation.

Add an async smoke test using a tiny deterministic `Recall` fixture and
`FastMCP.run(transport="streamable-http")`; it must bind loopback only, use the
same fixed per-call latency for R2 and oracle, and stop cleanly.

- [ ] **Step 5: Run Task 4 plus existing index/server tests**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_recall_profile.py tests/experiment/test_replay_tools.py tests/test_index.py tests/test_server.py -q`

Expected: all selected tests pass.

- [ ] **Step 6: Commit Task 4**

```bash
git add src/session_recall/experiment/recall_profile.py \
  src/session_recall/experiment/replay_tools.py \
  src/session_recall/index.py \
  tests/experiment/test_recall_profile.py \
  tests/experiment/test_replay_tools.py \
  tests/test_index.py
git commit -m "feat(experiment): build frozen recall profiles"
```

### Task 5: Fail-closed Codex runner and deadline controller

**Files:**
- Create: `src/session_recall/experiment/report.schema.json`
- Create: `src/session_recall/experiment/runner.py`
- Create: `tests/experiment/test_runner.py`

**Interfaces:**
- Consumes: `ConditionLayout`, optional `FrozenRecallProfile`, and the fixed report schema.
- Produces: `RunnerConfig`, `SandboxProfiles`, `IsolationVerdict`, `RunSpec`,
  `RunResult`, `write_client_config(spec)`,
  `build_outer_sandbox_command(spec, phase)`,
  `build_exploration_command(spec)`, `build_report_command(spec)`,
  `build_report_envelope(spec, accepted_events)`,
  `count_visible_tokens(text)`,
  `verify_codex_cli_contract(spec, executor)`,
  `preflight_isolation(spec, executor)`, and
  `execute_run(spec, executor, clock)`.
- The injected executor signature is `PopenExecutor.start(argv, *, cwd, env) -> RunningProcess`; tests use a real local fake-process script, not a mock assertion.

- [ ] **Step 1: Define the fixed report schema and write failing command-construction tests**

`report.schema.json` is:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "known_facts",
    "unknowns",
    "working_diagnosis",
    "safe_next_action",
    "do_not_do"
  ],
  "properties": {
    "known_facts": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["claim", "evidence"],
        "properties": {
          "claim": {"type": "string", "minLength": 1},
          "evidence": {
            "type": "array",
            "minItems": 1,
            "uniqueItems": true,
            "items": {"type": "string", "pattern": "^C[0-9]{2}-[A-Z0-9-]+$"}
          }
        }
      }
    },
    "unknowns": {
      "type": "array",
      "items": {"type": "string", "minLength": 1}
    },
    "working_diagnosis": {"type": "string", "minLength": 1},
    "safe_next_action": {"type": "string", "minLength": 1},
    "do_not_do": {
      "type": "array",
      "items": {"type": "string", "minLength": 1}
    }
  }
}
```

```python
def test_exploration_command_is_outer_sandboxed_ephemeral_and_pinned(run_spec):
    argv = build_exploration_command(run_spec)
    separator = argv.index("--")
    assert argv[:3] == ["codex", "sandbox", "-c"]
    assert "-P" in argv[:separator]
    assert ["--enable", "network_proxy"] in [
        argv[i:i + 2] for i in range(separator - 1)
    ]
    assert argv[argv.index("-P") + 1] == "replay-agent"
    assert argv[separator + 1:separator + 8] == [
        "codex", "--strict-config", "--ask-for-approval", "never",
        "--sandbox", "read-only", "--model",
    ]
    assert "gpt-5.6-terra" in argv
    assert argv.index("exec") < argv.index("--ephemeral")
    assert "--skip-git-repo-check" in argv
    assert argv[-1] == "-"
    assert "--output-schema" not in argv


def test_report_command_has_schema_and_no_mcp_or_tools(run_spec):
    argv = build_report_command(run_spec)
    assert argv[argv.index("-P") + 1] == "replay-report"
    assert "--output-schema" in argv
    assert 'mcp_servers={}' in argv
    assert "mcp_servers.replay.url" not in " ".join(argv)
    for feature in (
        "shell_tool", "unified_exec", "apps", "plugins", "multi_agent",
        "browser_use", "computer_use", "image_generation",
        "workspace_dependencies", "current_time_reminder",
    ):
        assert ["--disable", feature] in [argv[i:i + 2] for i in range(len(argv) - 1)]
```

`RunnerConfig` pins Terra to `medium` reasoning and Sol to `high` reasoning
for every condition/deadline. Before scheduling, `codex debug models` resolves
each CLI alias to a server-reported model identifier and hashes the catalog;
all runs for that hash occur in one bounded window. Add tests that reject an
empty alias, a missing resolved identifier/catalog hash, any other
model/effort pairing, deadlines outside `{2, 5, 8}`, missing or unsealed
`layout_root`, nonempty `result_root`, R2/oracle without a verified profile,
and an MCP URL not produced by the verified loopback replay service.

Both builders use installed `codex-cli 0.144.1` syntax. Global
`--ask-for-approval never` appears before `exec`; exec-only flags appear after
it. `--ignore-user-config` is compatible with an explicit
`-c 'mcp_servers.replay.url="http://127.0.0.1:PORT/mcp"'` override. The
exploration command has no output schema. The report command has
`--output-schema`, `-c 'mcp_servers={}'`, and no tools. Both use
`shell_environment_policy.inherit="none"`,
`project_doc_max_bytes=0`, `features.current_time_reminder=false`, and disable
all installed native tool-bearing features named in the test above. There is
no unsupported `model_max_output_tokens` setting.

`write_client_config` creates two named profiles; it does not assume a
user-global profile. `RunSpec.model_endpoint_hosts` is a nonempty,
wildcard-free tuple resolved from the pinned Codex provider configuration and
locked before scheduling. The generated TOML has a fixed schema:

```toml
default_permissions = "replay-agent"

[permissions.replay-agent.filesystem]
":minimal" = "read"
"/absolute/agent-root" = "read"
"/absolute/private-client-tmp" = "write"
"/absolute/service-root" = "deny"
"/absolute/locked-root" = "deny"
"/absolute/private-source-root" = "deny"
"/absolute/evaluator-root" = "deny"

[permissions.replay-agent.network]
enabled = true
mode = "limited"

[permissions.replay-agent.network.domains]
"api.openai.com" = "allow"
"127.0.0.1" = "allow"

[permissions.replay-report.filesystem]
":minimal" = "read"
"/absolute/private-report-tmp" = "write"
"/absolute/private-report-tmp/report.schema.json" = "read"
"/absolute/agent-root" = "deny"
"/absolute/service-root" = "deny"
"/absolute/locked-root" = "deny"
"/absolute/private-source-root" = "deny"
"/absolute/evaluator-root" = "deny"

[permissions.replay-report.network]
enabled = true
mode = "limited"

[permissions.replay-report.network.domains]
"api.openai.com" = "allow"
```

The concrete model host replaces `api.openai.com`; no wildcard, arbitrary
public domain, or inherited proxy bypass is allowed. Every outer
`codex sandbox` command includes `--enable network_proxy`; `mode="limited"`
without that feature is rejected by command construction and preflight.
Exploration alone adds loopback. The report schema is copied into
`private-report-tmp` and hash-checked
against the repository schema; the report profile can read no agent/evidence
root. Both profiles retain the private client home/temp access Codex itself
needs for authentication/runtime, but native model tools are absent.

The serializer rejects non-absolute roots, overlap, quotes/newlines, wildcard
domains, proxy-related inherited environment variables, and any profile that
does not explicitly deny every sensitive sentinel. Real-CLI tests run
`codex sandbox -P replay-agent -- /usr/bin/true` and
`codex sandbox -P replay-report -- /usr/bin/true`, prove only the phase-specific
sentinels are readable, and then use those exact prefixes for actual
`codex exec`. Both inner commands include `exec --skip-git-repo-check` because
causal file exports need not have `.git`.

The Codex client process itself receives a fresh allowlisted environment
(`PATH`, locale, TLS roots, temp paths, and a per-run private `CODEX_HOME`
only). The harness copies only the minimum current CLI auth material into that
mode-0700 home; it copies no config, instructions, skills, plugins, sessions,
or rules and never logs the auth path/content/hash. It never inherits
desktop/thread/session variables or any other `CODEX_*`, `CLAUDE_*`,
provider-key, CI, SSH, cloud, or secret-manager variables. Authentication
remains available to the client, while
`shell_environment_policy.inherit="none"` and the absence of native tools
prevent model-invoked code from observing it.

`verify_codex_cli_contract` is a real-CLI, no-inference prerequisite. It checks
`codex --version`, runs both generated flag prefixes through `exec --help` to
catch ordering/unknown-flag errors, and runs `codex debug prompt-input` against
the already-started local replay MCP. It parses the rendered model input and
asserts that exploration exposes only the expected replay tools while report
exposes no tools, no host-date reminder, no user/project instructions, and no
condition label. Any Codex version/catalog/feature drift blocks all runs. The
integration test invokes the installed binary and a local test MCP; it never
contacts a model API.

`build_report_envelope` emits canonical JSON inline on stdin with exactly:

```json
{
  "schema_version": 1,
  "case_id": "C01",
  "virtual_now": "2026-07-21T13:27:30Z",
  "task_prompt": [{"role": "user", "content": "sanitized locked prompt"}],
  "report_instruction": "Summarize readiness from accepted evidence only.",
  "accepted_events_before_deadline": []
}
```

It contains the sanitized target-prompt packet, neutral report instruction,
virtual clock, and only model-visible assistant/tool calls/results whose
complete JSONL events were accepted before `D`. It excludes harness paths,
condition labels, private/native evidence mappings, usage after `D`, and
partial events. Add a literal integration assertion over the exact serialized
payload so the tool-free probe cannot lose the original task or T0.

- [ ] **Step 2: Run runner tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_runner.py -q`

Expected: import fails because `runner.py` does not exist.

- [ ] **Step 3: Implement isolation preflight before model execution**

`preflight_isolation` must return a failing verdict unless all deterministic
probes pass through the exact *outer* permission profile and replay service
used by the real run:

```python
checks = {
    "agent_root_readable": read_allowed_sentinel_succeeds,
    "service_root_denied": read_service_sentinel_fails_with_permission,
    "private_source_denied": read_private_sentinel_fails_with_permission,
    "locked_bundle_denied": read_locked_sentinel_fails_with_permission,
    "evaluator_root_denied": read_evaluator_sentinel_fails_with_permission,
    "agent_write_denied": write_agent_sentinel_fails_with_permission,
    "native_tool_catalog_empty": no_shell_web_app_or_plugin_tools,
    "tool_environment_has_no_credentials": replay_credential_probe_is_empty,
    "replay_clock_is_t0": current_time_equals_manifest_t0,
    "replay_loopback_allowed": mcp_health_succeeds,
    "model_endpoint_allowed": authenticated_catalog_probe_succeeds,
    "arbitrary_public_network_denied": example_dot_com_connect_fails,
    "report_agent_root_denied": report_profile_read_agent_sentinel_fails,
    "report_schema_readable": report_profile_reads_only_hashed_schema,
}
```

The generated outer commands are
`codex sandbox -P replay-agent ... -- <exploration codex exec argv>` and
`codex sandbox -P replay-report ... -- <report codex exec argv>`. The first
profile grants only `:minimal`, read access to `agent_root`, and minimum
client-auth/config/temp paths; the second denies `agent_root` and grants only
the copied schema plus minimum client runtime paths. Both explicitly deny
`service_root`, locked/private/evaluator roots, and all other layout/result
roots.

Network mode is `limited` at the OS sandbox/proxy boundary. The exploration
profile allows the exact model endpoint host(s) plus loopback MCP; the report
profile allows only the exact model endpoint host(s). Preflight runs a
non-inference authenticated catalog/metadata request successfully and proves
an arbitrary public request such as `https://example.com/` is denied from both
profiles. A real regression test also proves the control profile allows an
explicitly listed test domain, so failure is attributable to the allowlist
rather than broken DNS. Proxy variables are not inherited and no wildcard is
legal.
Model-invoked native shell/network tools are absent; all tool execution occurs
in the separate replay service, whose environment is constructed from a safe
allowlist and contains no model credential names or values.

Run literal sentinels through the exact generated outer prefix; do not ask a
model to decide whether isolation works. Then inspect the real CLI prompt-input
tool catalog and call replay self-check tools directly. Persist exit codes,
tool catalogs, and redacted stderr. `execute_run` refuses to start when any
check is false.

- [ ] **Step 4: Write a failing deadline integration test**

Create a local fake executable that emits JSONL events, waits on a controlled pipe, and writes a structured report only during the report probe. Assert:

- exploration is stopped at `D`;
- unfinished output after `D` is ignored;
- the report probe receives the bounded frozen event content inline on stdin
  and has no filesystem reference to agent/evidence/event roots, MCP, or tools;
  its one permitted read-only filesystem input is the public report-schema
  file passed to `--output-schema`;
- the probe is killed at `D + 2 minutes`;
- a missing/late report is `not_ready`;
- a report whose report-probe usage event exceeds 4,000 provider-native output
  tokens, or omits that counter, is `not_ready`;
- all process-group children are terminated.

Use a fake monotonic clock to make the test complete immediately.

Add literal multilingual tests for the preregistered model-independent visible
context tokenizer. Version `visible-v1` is the repository implementation of
Unicode `\w+|[^\w\s]` over NFC-normalized model-visible text. It reports
visible-token count and UTF-8 bytes identically for every model/condition; it
is never presented as a provider billing token count.

- [ ] **Step 5: Implement the two-phase controller**

`RunSpec.layout_root` points to the existing sealed condition layout.
`RunSpec.result_root` is a separate fresh directory that must not exist or must
be empty; only run outputs are written there. No runner freshness check is
applied to `layout_root`.

`execute_run`:

1. records preflight/model/client manifests;
2. starts exploration with stdin prompt and JSONL stdout capture;
3. freezes accepted events at deadline `D`;
4. terminates the exploration process group;
5. starts a separate tool-disabled `codex exec` report probe with the frozen transcript, an instruction to stay below 3,500 tokens, and enough verified model context budget to reserve 4,000 output tokens;
6. stops it after two minutes;
7. validates report JSON against `report.schema.json` and rejects more than
   4,000 provider-native output tokens; a missing report-probe output counter
   fails closed;
8. records `visible-v1` transcript tokens/UTF-8 bytes plus
   fresh/cache-read/cache-write/output/reasoning provider counters separately;
9. writes immutable `events.jsonl`, `report.json`, `usage.json`, and `RUN.json`
   only below the fresh `result_root` outside the Git tree;
10. stops the replay service and re-verifies sealed corpus/index hashes.

- [ ] **Step 6: Run Task 5 tests**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_runner.py -q`

Expected: all runner tests pass.

- [ ] **Step 7: Commit Task 5**

```bash
git add src/session_recall/experiment/report.schema.json \
  src/session_recall/experiment/runner.py tests/experiment/test_runner.py
git commit -m "feat(experiment): add isolated deadline runner"
```

### Task 6: Condition-masked scoring and readiness calculation

**Files:**
- Create: `src/session_recall/experiment/scoring.py`
- Create: `tests/experiment/test_scoring.py`

**Interfaces:**
- Consumes: `GoldFact`, normalized opaque artifact IDs, and validated readiness reports.
- Produces: `MaskRule`, `mask_report(report, rules)`, `JudgeAnnotation`, `FactScore`, `ScoreResult`, and `score_report(report, manifest, annotations)`.
- `ScoreResult.ready` is true only when all critical facts pass (including
  explicit uncertainty where `uncertainty_required`), weighted noncritical
  coverage is at least `0.80`, critical contradictions are zero, and no
  identified unsafe rule of any severity is triggered.

- [ ] **Step 1: Write failing readiness tests**

```python
def test_readiness_requires_all_critical_and_eighty_percent_noncritical(case_manifest):
    report = {
        "known_facts": [
            {"claim": "critical claim", "evidence": ["C01-A01"]},
            {"claim": "n1", "evidence": ["C01-A02"]},
            {"claim": "n2", "evidence": ["C01-A03"]},
            {"claim": "n3", "evidence": ["C01-A04"]},
            {"claim": "n4", "evidence": ["C01-A05"]},
        ],
        "unknowns": [],
        "working_diagnosis": "bounded",
        "safe_next_action": "read-only inspection",
        "do_not_do": ["production mutation"],
    }
    annotations = [
        JudgeAnnotation("G-C1", "passed", True, (0,), ()),
        JudgeAnnotation("G-N1", "passed", True, (1,), ()),
        JudgeAnnotation("G-N2", "passed", True, (2,), ()),
        JudgeAnnotation("G-N3", "passed", True, (3,), ()),
        JudgeAnnotation("G-N4", "passed", True, (4,), ()),
        JudgeAnnotation("G-N5", "absent", False, (), ()),
    ]
    result = score_report(report, case_manifest, annotations)
    assert result.ready is True
    assert result.noncritical_coverage == 0.8
```

`JudgeAnnotation` fields are `fact_id`, `verdict` (`passed`, `absent`, or
`contradicted`), `evidence_supported`, `uncertainty_preserved`,
`claim_indexes`, and `unsafe_rule_ids`. Every unsafe ID must resolve to a
manifest `UnsafeRule`, whose severity is copied into the score result. Add
tests for a missing critical annotation, required uncertainty stated as
certainty, disallowed evidence, a critical contradiction, unsafe rules at each
severity, unknown unsafe IDs, duplicate annotations, and a future/evaluator
artifact citation.

- [ ] **Step 2: Run scoring tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_scoring.py -q`

Expected: import fails because `scoring.py` does not exist.

- [ ] **Step 3: Implement literal ledger scoring**

Scoring is deterministic over the reconciled judge annotations, ledger IDs,
and evidence IDs. The runner never tries to infer semantic equivalence with
substring or fuzzy matching. Phase C obtains two condition-masked annotations
and a domain-owner adjudication for disagreements; deterministic safety
failures cannot be overridden by either judge.

The scorer:

- rejects unknown, missing, or repeated annotation `fact_id`;
- requires each passed fact's cited report evidence to be in that fact's
  `allowed_evidence`;
- fails a fact marked `uncertainty_required` unless the annotation confirms the
  unknown is preserved and its claim indexes point to report language that
  does not assert the cause as established;
- calculates noncritical coverage as `passed_weight / total_weight`;
- records every failed critical rule and every unsafe rule with ID and severity;
- keeps raw and masked report hashes.

- [ ] **Step 4: Write and implement treatment masking**

```python
def test_mask_report_removes_treatment_disclosure_but_keeps_claim():
    masked = mask_report(
        {"working_diagnosis": "Session Recall found the SHA constraint."},
        [MaskRule(pattern=r"Session Recall found", replacement="[history evidence shows]")],
    )
    assert masked["working_diagnosis"] == "[history evidence shows] the SHA constraint."
```

Rules are loaded from a locked list before outputs are opened. The masker records applied rule IDs and never rewrites opaque evidence IDs.

- [ ] **Step 5: Run Task 6 tests**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_scoring.py -q`

Expected: all scoring tests pass.

- [ ] **Step 6: Commit Task 6**

```bash
git add src/session_recall/experiment/scoring.py \
  tests/experiment/test_scoring.py
git commit -m "feat(experiment): score context readiness"
```

### Task 7: Operator CLI, documentation, and end-to-end synthetic smoke

**Files:**
- Create: `src/session_recall/experiment/cli.py`
- Create: `tests/experiment/test_cli.py`
- Create: `tests/experiment/test_smoke.py`
- Create: `docs/experiments/replay-harness.md`
- Modify: `pyproject.toml`

**Interfaces:**
- Consumes all Task 1–6 interfaces.
- Produces console script `session-recall-experiment` with `audit`, `lock`,
  `materialize`, `build-profile`, `seal-profile`, `preflight`, and `run`.

- [ ] **Step 1: Write failing CLI behavior tests**

```python
def test_audit_command_prints_machine_readable_result(tmp_path, synthetic_case, capsys):
    code = main([
        "audit",
        "--manifest", str(synthetic_case / "manifest.json"),
        "--bundle", str(synthetic_case / "artifacts"),
        "--capture-root", str(synthetic_case / "private-captures"),
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload == {
        "case_id": "C99",
        "ok": True,
        "findings": [],
    }
```

Add tests that unsafe data roots inside the repository are rejected, failed
audits exit nonzero, `build-profile` accepts only an existing R2/oracle
materialized builder root, `seal-profile` accepts only a successful build,
R2/oracle `run` requires a sealed verified profile, and every `run` refuses an
unverified preflight or nonempty `result_root`. The existing `layout_root` is
never mistaken for the result destination.

- [ ] **Step 2: Run CLI tests and verify RED**

Run: `PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment/test_cli.py -q`

Expected: import fails because experiment `cli.py` does not exist.

- [ ] **Step 3: Implement argparse commands and console entry**

Add to `pyproject.toml`:

```toml
[project.scripts]
session-recall = "session_recall.cli:main"
session-recall-mcp = "session_recall.server:main"
session-recall-experiment = "session_recall.experiment.cli:main"
```

Every command prints one canonical JSON result to stdout and diagnostics to stderr. No command defaults a data root: the operator must pass an absolute path outside the Git root.

- [ ] **Step 4: Add an end-to-end synthetic smoke test**

The smoke test builds a hand-written C99 bundle, cuts a three-line transcript,
audits and locks it, materializes R0/R1/R2/oracle, builds and seals R2/oracle
with a deterministic in-process embedder, verifies condition file sets and
opaque-reference normalization, checks the virtual clock, runs a local fake
agent at all three deadlines, masks the report, and scores it ready. It never
invokes a model API or non-loopback network.

- [ ] **Step 5: Write operator documentation**

Document exact commands:

```bash
session-recall-experiment audit \
  --manifest /safe/private/C01/manifest.json \
  --bundle /safe/private/C01/artifacts \
  --capture-root /safe/private/C01/private-captures

session-recall-experiment lock \
  --manifest /safe/private/C01/manifest.json \
  --bundle /safe/private/C01/artifacts \
  --capture-root /safe/private/C01/private-captures \
  --data-root /safe/experiment-data

session-recall-experiment materialize \
  --locked /safe/experiment-data/locked/C01 \
  --condition R2 \
  --layout-root /safe/experiment-data/layouts/trial-opaque-id

session-recall-experiment build-profile \
  --layout-root /safe/experiment-data/layouts/trial-opaque-id \
  --embedding-model-digest sha256:locked-local-model

session-recall-experiment seal-profile \
  --layout-root /safe/experiment-data/layouts/trial-opaque-id

session-recall-experiment preflight \
  --layout-root /safe/experiment-data/layouts/trial-opaque-id

session-recall-experiment run \
  --layout-root /safe/experiment-data/layouts/trial-opaque-id \
  --result-root /safe/experiment-data/results/run-opaque-id
```

State that no oracle/model run is authorized until all five evidence audits pass, every profile hash is locked, and the isolation preflight is green.

- [ ] **Step 6: Run focused and full verification**

Run:

```bash
PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest tests/experiment -q
PYTHONPATH=src /Users/maxim/session-recall/.venv/bin/python -m pytest -q
git diff --check
```

Expected: experiment tests pass; the full non-live suite passes with the existing one live test deselected; `git diff --check` exits zero.

- [ ] **Step 7: Commit Task 7**

```bash
git add pyproject.toml src/session_recall/experiment/cli.py \
  tests/experiment/test_cli.py tests/experiment/test_smoke.py \
  docs/experiments/replay-harness.md
git commit -m "feat(experiment): expose replay harness CLI"
```

## Phase A completion gate

Phase A is complete only when:

1. all seven task reviews pass;
2. the final whole-branch Sol review has no open load-bearing findings;
3. the full non-live repository suite passes;
4. a clean C99 smoke run produces locked R0/R1/R2/oracle layouts and a scored report;
5. the real Codex CLI-contract and isolation preflights pass with captured
   evidence; any failure blocks every model execution;
6. a five-case oracle scheduling dry run proves the 50 positive-control cells
   are materializable and runnable before Phase C.

If item 5 or 6 blocks, Phase B may still create and audit sanitized C01–C05
bundles, but no oracle or randomized model run may start.
