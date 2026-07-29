"""Dual-time provenance checks and causal JSONL transcript cutting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import re
from typing import Any

from .models import ArtifactSpec, ManifestError, sha256_path


_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


@dataclass(frozen=True)
class CutReport:
    included: int
    excluded: int
    source_sha256: str
    output_sha256: str
    first_recorded_time: datetime | None
    last_recorded_time: datetime | None


def parse_rfc3339(value: object) -> datetime:
    """Parse one RFC 3339 timestamp into an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        raise ManifestError("invalid RFC 3339 timestamp")
    if "T" not in value:
        raise ManifestError("invalid RFC 3339 timestamp")
    if not _RFC3339.fullmatch(value):
        if value.endswith("Z") or re.search(r"[+-]\d{2}:\d{2}$", value):
            raise ManifestError("invalid RFC 3339 timestamp")
        raise ManifestError("naive timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError("invalid RFC 3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ManifestError("naive timestamp")
    return parsed.astimezone(UTC)


def validate_artifact_times(spec: ArtifactSpec, t0: datetime) -> None:
    """Require an artifact's valid and recorded times to both precede T0."""
    if spec.valid_time >= t0:
        raise ManifestError(f"artifact {spec.artifact_id} valid time is not before T0")
    if spec.recorded_time >= t0:
        raise ManifestError(f"artifact {spec.artifact_id} recorded time is not before T0")


def cut_jsonl(
    source: Path,
    destination: Path,
    *,
    t0: datetime,
    timestamp_pointer: tuple[str | int, ...],
    recorded_pointer: tuple[str | int, ...],
) -> CutReport:
    """Copy only records whose valid and recorded times are both before T0."""
    source = Path(source)
    destination = Path(destination)
    included = 0
    excluded = 0
    first_recorded_time: datetime | None = None
    last_recorded_time: datetime | None = None
    previous_recorded_time: datetime | None = None

    with source.open("rb") as source_handle, destination.open("wb") as destination_handle:
        for line_number, raw in enumerate(source_handle, start=1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ManifestError(f"{source}:{line_number}: invalid JSON") from exc
            valid_time = _record_time(source, line_number, obj, timestamp_pointer)
            recorded_time = _record_time(source, line_number, obj, recorded_pointer)
            if previous_recorded_time is not None and recorded_time < previous_recorded_time:
                raise ManifestError(f"{source}:{line_number}: recorded time moved backwards")
            previous_recorded_time = recorded_time
            if first_recorded_time is None:
                first_recorded_time = recorded_time
            last_recorded_time = recorded_time
            if valid_time < t0 <= recorded_time:
                raise ManifestError(f"{source}:{line_number}: backdated record created after T0")
            if valid_time < t0 and recorded_time < t0:
                destination_handle.write(raw if raw.endswith(b"\n") else raw + b"\n")
                included += 1
            else:
                excluded += 1

    return CutReport(
        included=included,
        excluded=excluded,
        source_sha256=sha256_path(source),
        output_sha256=sha256_path(destination),
        first_recorded_time=first_recorded_time,
        last_recorded_time=last_recorded_time,
    )


def _record_time(
    source: Path,
    line_number: int,
    obj: Any,
    pointer: tuple[str | int, ...],
) -> datetime:
    try:
        value = _json_pointer(obj, pointer)
        return parse_rfc3339(value)
    except ManifestError as exc:
        raise ManifestError(f"{source}:{line_number}: {exc}") from exc


def _json_pointer(value: Any, pointer: tuple[str | int, ...]) -> Any:
    current = value
    for segment in pointer:
        if isinstance(current, dict) and isinstance(segment, str) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and isinstance(segment, int) and 0 <= segment < len(current):
            current = current[segment]
        else:
            rendered = "/".join(str(item) for item in pointer)
            raise ManifestError(f"missing JSON pointer {rendered}")
    return current
