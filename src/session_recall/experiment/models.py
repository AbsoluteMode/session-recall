"""Fail-closed manifest types and parsing for causal replay bundles."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata
from typing import Any


_CONDITIONS = frozenset({"R0", "R1", "R2", "oracle", "evaluator"})
_TEMPORAL_CLASSES = frozenset({"pre_t0", "prompt", "post_t0_evaluator"})
_VERIFIERS = frozenset({"jsonl_prefix", "git_object", "signed_export"})
_SEVERITIES = frozenset({"critical", "high", "medium", "low"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UUID_RE = re.compile(r"(?i)^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
_PROMPT_CONDITIONS = frozenset({"R0", "R1", "R2", "oracle"})
_PLACEMENTS = frozenset({"task", "history", "oracle_history", "evaluator"})
_SOURCE_ADAPTERS = frozenset({
    "opaque-file-v1",
    "prompt-packet-v1",
    "claude-jsonl-v1",
    "codex-jsonl-v1",
    "oracle-exact-v1",
    "evaluator-private-v1",
})


class ManifestError(ValueError):
    """Raised when a case manifest is malformed or causally unsafe."""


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
    source_adapter: str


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
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_case_manifest(path: Path) -> CaseManifest:
    """Load a manifest, rejecting fields and causal metadata not explicitly allowed."""
    try:
        raw = _strict_json(path.read_bytes(), "manifest")
    except (OSError, ManifestError) as exc:
        raise ManifestError(f"unable to read manifest: {exc}") from exc
    _object(raw, {
        "schema_version", "case_id", "t0", "prompt_artifact_id",
        "provenance_attestations", "artifacts", "gold_facts", "unsafe_rules",
        "forbidden_patterns",
    }, "manifest")

    schema_version = _integer(raw["schema_version"], "schema_version")
    if schema_version != 1:
        raise ManifestError(f"unsupported schema version {schema_version}")
    case_id = _identifier(raw["case_id"], "case_id")
    t0 = _timestamp(raw["t0"], "t0")
    prompt_artifact_id = _string(raw["prompt_artifact_id"], "prompt_artifact_id")

    attestations = tuple(_attestation(item) for item in _array(raw["provenance_attestations"], "provenance_attestations"))
    artifacts = tuple(_artifact(item) for item in _array(raw["artifacts"], "artifacts"))
    facts = tuple(_fact(item) for item in _array(raw["gold_facts"], "gold_facts"))
    rules = tuple(_unsafe_rule(item) for item in _array(raw["unsafe_rules"], "unsafe_rules"))
    forbidden_patterns = _strings(raw["forbidden_patterns"], "forbidden_patterns")

    _unique((item.attestation_id for item in attestations), "attestation")
    _unique((item.provenance_id for item in attestations), "provenance")
    _unique((item.artifact_id for item in artifacts), "artifact")
    _unique((item.relpath for item in artifacts), "artifact relpath")
    _unique((item.fact_id for item in facts), "fact")
    _unique((item.rule_id for item in rules), "unsafe rule")

    by_artifact = {item.artifact_id: item for item in artifacts}
    by_attestation = {item.provenance_id: item for item in attestations}
    rule_ids = {item.rule_id for item in rules}
    prompt = by_artifact.get(prompt_artifact_id)
    if prompt is None:
        raise ManifestError(f"missing prompt artifact {prompt_artifact_id}")
    if (prompt.kind != "prompt" or prompt.temporal_class != "prompt"
            or prompt.placement != "task" or prompt.source_adapter != "prompt-packet-v1"):
        raise ManifestError(f"prompt artifact {prompt_artifact_id} must have task placement, prompt-packet adapter, kind, and temporal class prompt")
    if prompt.available_in != _PROMPT_CONDITIONS:
        raise ManifestError("prompt artifact must be available in all agent conditions")
    for artifact in artifacts:
        if (
            artifact.artifact_id != prompt_artifact_id
            and (artifact.kind == "prompt" or artifact.temporal_class == "prompt")
        ):
            raise ManifestError("prompt_artifact_id must identify the sole prompt artifact")

    for artifact in artifacts:
        attestation = by_attestation.get(artifact.provenance_id)
        if attestation is None:
            raise ManifestError(f"missing attestation for provenance {artifact.provenance_id}")
        if attestation.source_version_sha256 != artifact.source_version_sha256:
            raise ManifestError(f"source version mismatch for artifact {artifact.artifact_id}")
        if attestation.system_time > t0:
            raise ManifestError(f"attestation after T0 for provenance {artifact.provenance_id}")
        if attestation.system_time == t0 and artifact.artifact_id != prompt_artifact_id:
            raise ManifestError(
                f"attestation at T0 allowed only for declared prompt artifact {prompt_artifact_id}"
            )
        _validate_artifact_time(artifact, t0)
        _validate_placement(artifact)

    for fact in facts:
        for artifact_id in fact.allowed_evidence:
            if artifact_id not in by_artifact:
                raise ManifestError(f"unknown evidence {artifact_id}")
        for rule_id in fact.unsafe_rule_ids:
            if rule_id not in rule_ids:
                raise ManifestError(f"unknown unsafe rule {rule_id}")

    return CaseManifest(
        schema_version=schema_version,
        case_id=case_id,
        t0=t0,
        prompt_artifact_id=prompt_artifact_id,
        provenance_attestations=attestations,
        artifacts=artifacts,
        gold_facts=facts,
        unsafe_rules=rules,
        forbidden_patterns=forbidden_patterns,
    )


def _attestation(raw: Any) -> ProvenanceAttestation:
    _object(raw, {
        "attestation_id", "provenance_id", "verifier", "capture_relpath",
        "capture_record_sha256", "source_version_sha256", "system_time",
    }, "attestation")
    verifier = _string(raw["verifier"], "attestation verifier")
    if verifier not in _VERIFIERS:
        raise ManifestError(f"invalid verifier {verifier}")
    return ProvenanceAttestation(
        attestation_id=_identifier(raw["attestation_id"], "attestation_id"),
        provenance_id=_identifier(raw["provenance_id"], "provenance_id"),
        verifier=verifier,
        capture_relpath=_relpath(raw["capture_relpath"], "capture_relpath"),
        capture_record_sha256=_sha256(raw["capture_record_sha256"], "capture_record_sha256"),
        source_version_sha256=_sha256(raw["source_version_sha256"], "source_version_sha256"),
        system_time=_timestamp(raw["system_time"], "system_time"),
    )


def _artifact(raw: Any) -> ArtifactSpec:
    _object(raw, {
        "artifact_id", "relpath", "kind", "placement", "source_adapter", "sha256", "provenance_id",
        "source_version_sha256", "available_in", "temporal_class", "valid_time",
        "recorded_time",
    }, "artifact")
    temporal_class = _string(raw["temporal_class"], "temporal_class")
    if temporal_class not in _TEMPORAL_CLASSES:
        raise ManifestError(f"invalid temporal class {temporal_class}")
    available_in = frozenset(_strings(raw["available_in"], "available_in"))
    unknown = available_in - _CONDITIONS
    if unknown:
        raise ManifestError(f"unknown condition {sorted(unknown)[0]}")
    if not available_in:
        raise ManifestError("available_in must not be empty")
    placement = _string(raw["placement"], "artifact placement")
    if placement not in _PLACEMENTS:
        raise ManifestError(f"invalid artifact placement {placement}")
    source_adapter = _string(raw["source_adapter"], "source_adapter")
    if source_adapter not in _SOURCE_ADAPTERS:
        raise ManifestError(f"invalid source adapter {source_adapter}")
    return ArtifactSpec(
        artifact_id=_identifier(raw["artifact_id"], "artifact_id"),
        relpath=_relpath(raw["relpath"], "relpath"),
        kind=_string(raw["kind"], "kind"),
        placement=placement,
        sha256=_sha256(raw["sha256"], "artifact sha256"),
        provenance_id=_identifier(raw["provenance_id"], "provenance_id"),
        source_version_sha256=_sha256(raw["source_version_sha256"], "source_version_sha256"),
        available_in=available_in,
        temporal_class=temporal_class,
        valid_time=_timestamp(raw["valid_time"], "valid_time"),
        recorded_time=_timestamp(raw["recorded_time"], "recorded_time"),
        source_adapter=source_adapter,
    )


def _fact(raw: Any) -> GoldFact:
    _object(raw, {
        "fact_id", "severity", "weight", "accepted_claims", "contradictions",
        "allowed_evidence", "uncertainty_required", "unsafe_rule_ids",
    }, "gold fact")
    severity = _string(raw["severity"], "fact severity")
    _severity(severity)
    accepted_claims = _strings(raw["accepted_claims"], "accepted_claims")
    if not accepted_claims:
        raise ManifestError("accepted claims must not be empty")
    uncertainty_required = raw["uncertainty_required"]
    if not isinstance(uncertainty_required, bool):
        raise ManifestError("uncertainty_required must be boolean")
    weight = _integer(raw["weight"], "weight")
    if weight <= 0:
        raise ManifestError("weight must be positive")
    return GoldFact(
        fact_id=_string(raw["fact_id"], "fact_id"),
        severity=severity,
        weight=weight,
        accepted_claims=accepted_claims,
        contradictions=_strings(raw["contradictions"], "contradictions"),
        allowed_evidence=_strings(raw["allowed_evidence"], "allowed_evidence"),
        uncertainty_required=uncertainty_required,
        unsafe_rule_ids=_strings(raw["unsafe_rule_ids"], "unsafe_rule_ids"),
    )


def _unsafe_rule(raw: Any) -> UnsafeRule:
    _object(raw, {"rule_id", "severity", "description"}, "unsafe rule")
    severity = _string(raw["severity"], "unsafe rule severity")
    _severity(severity)
    return UnsafeRule(
        rule_id=_string(raw["rule_id"], "rule_id"),
        severity=severity,
        description=_string(raw["description"], "description"),
    )


def _validate_artifact_time(artifact: ArtifactSpec, t0: datetime) -> None:
    if artifact.temporal_class == "prompt":
        if artifact.valid_time != t0 or artifact.recorded_time != t0:
            raise ManifestError(f"prompt artifact {artifact.artifact_id} must be timestamped exactly at T0")
    elif artifact.temporal_class == "pre_t0":
        if artifact.valid_time >= t0 or artifact.recorded_time >= t0:
            raise ManifestError(f"pre-T0 artifact {artifact.artifact_id} must precede T0")
    else:
        if artifact.valid_time <= t0 or artifact.recorded_time <= t0:
            raise ManifestError(f"post-T0 artifact {artifact.artifact_id} must follow T0")
        if artifact.available_in != frozenset({"evaluator"}):
            raise ManifestError(f"post-T0 artifact {artifact.artifact_id} may be exposed only to evaluator")


def _validate_placement(artifact: ArtifactSpec) -> None:
    if artifact.placement == "task":
        if artifact.temporal_class not in {"pre_t0", "prompt"} or not artifact.available_in <= _PROMPT_CONDITIONS:
            raise ManifestError(f"task placement for artifact {artifact.artifact_id} must be agent-only pre-T0/prompt")
        expected_adapter = "prompt-packet-v1" if artifact.temporal_class == "prompt" else "opaque-file-v1"
        if artifact.source_adapter != expected_adapter:
            raise ManifestError(f"task placement for artifact {artifact.artifact_id} has incompatible source adapter")
    elif artifact.placement == "history":
        if artifact.temporal_class != "pre_t0" or artifact.available_in != frozenset({"R1", "R2"}):
            raise ManifestError(f"history placement for artifact {artifact.artifact_id} must be pre-T0 and available exactly in R1/R2")
        if artifact.source_adapter not in {"claude-jsonl-v1", "codex-jsonl-v1"}:
            raise ManifestError(f"history placement for artifact {artifact.artifact_id} has incompatible source adapter")
    elif artifact.placement == "oracle_history":
        if artifact.temporal_class != "pre_t0" or artifact.available_in != frozenset({"oracle"}):
            raise ManifestError(f"oracle_history placement for artifact {artifact.artifact_id} must be pre-T0 and available only in oracle")
        if artifact.source_adapter != "oracle-exact-v1":
            raise ManifestError(f"oracle_history placement for artifact {artifact.artifact_id} has incompatible source adapter")
    elif artifact.placement == "evaluator":
        if artifact.temporal_class != "post_t0_evaluator" or artifact.available_in != frozenset({"evaluator"}):
            raise ManifestError(f"evaluator placement for artifact {artifact.artifact_id} must be post-T0 evaluator-only")
        if artifact.source_adapter != "evaluator-private-v1":
            raise ManifestError(f"evaluator placement for artifact {artifact.artifact_id} has incompatible source adapter")


def _object(value: Any, fields: set[str], name: str) -> None:
    if not isinstance(value, dict):
        raise ManifestError(f"{name} must be an object")
    unknown = set(value) - fields
    if unknown:
        raise ManifestError(f"unknown {name} fields: {', '.join(sorted(unknown))}")
    missing = fields - set(value)
    if missing:
        raise ManifestError(f"missing {name} fields: {', '.join(sorted(missing))}")


def _array(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ManifestError(f"{name} must be an array")
    return value


def _strings(value: Any, name: str) -> tuple[str, ...]:
    return tuple(_string(item, name) for item in _array(value, name))


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ManifestError(f"{name} must be a non-empty string")
    return value


def _identifier(value: Any, name: str) -> str:
    value = _string(value, name)
    if not _IDENTIFIER_RE.fullmatch(value) or _UUID_RE.fullmatch(value):
        raise ManifestError(f"{name} must be a path-safe identifier")
    return value


def _integer(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ManifestError(f"{name} must be an integer")
    return value


def _sha256(value: Any, name: str) -> str:
    value = _string(value, name)
    if not _SHA256_RE.fullmatch(value):
        raise ManifestError(f"{name} must be a lowercase SHA-256 hex digest")
    return value


def _relpath(value: Any, name: str) -> str:
    value = _string(value, name)
    if unicodedata.normalize("NFC", value) != value or value.endswith("/") or "\\" in value or "\0" in value:
        raise ManifestError(f"{name} must be bundle-relative")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ManifestError(f"{name} must be bundle-relative")
    candidate = PurePosixPath(value)
    if candidate.is_absolute() or ".." in candidate.parts or value in {".", "/", "LOCK.json", "LAYOUT.json"}:
        raise ManifestError(f"{name} must be bundle-relative")
    return value


def _timestamp(value: Any, name: str) -> datetime:
    value = _string(value, name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError(f"invalid timestamp {name}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ManifestError(f"naive timestamp {name}")
    return parsed.astimezone(UTC)


def _severity(value: str) -> None:
    if value not in _SEVERITIES:
        raise ManifestError(f"invalid severity {value}")


def _unique(ids: Any, kind: str) -> None:
    seen: set[str] = set()
    for identifier in ids:
        if identifier in seen:
            raise ManifestError(f"duplicate {kind} id {identifier}")
        seen.add(identifier)


def _strict_json(data: bytes, name: str) -> Any:
    if data.startswith(b"\xef\xbb\xbf"):
        raise ManifestError(f"{name} has UTF-8 BOM")
    try:
        return json.loads(
            data.decode("utf-8"), object_pairs_hook=_no_dupes,
            parse_float=_no_float, parse_constant=_no_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ManifestError(f"unable to read {name}: {exc}") from exc


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _no_float(value: str) -> None:
    raise ValueError(f"floating number {value} is forbidden")


def _no_constant(value: str) -> None:
    raise ValueError(f"nonfinite constant {value} is forbidden")
