"""Dual-time provenance checks and causal JSONL transcript cutting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import tempfile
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
    fraction = re.search(r"\.(\d+)(?:Z|[+-]\d{2}:\d{2})$", value)
    if fraction is not None and len(fraction.group(1)) > 6:
        raise ManifestError("fractional seconds must not exceed microsecond precision")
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
    _require_aware(t0, "T0")
    _require_aware(spec.valid_time, "valid time")
    _require_aware(spec.recorded_time, "recorded time")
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
    _require_aware(t0, "T0")
    included = 0
    excluded = 0
    first_recorded_time: datetime | None = None
    last_recorded_time: datetime | None = None
    previous_recorded_time: datetime | None = None

    temporary_path: Path | None = None
    try:
        with source.open("rb") as source_handle, tempfile.NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as destination_handle:
            temporary_path = Path(destination_handle.name)
            for line_number, raw in enumerate(source_handle, start=1):
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw, parse_constant=_reject_json_constant)
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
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
            destination_handle.flush()
            os.fsync(destination_handle.fileno())
        os.replace(temporary_path, destination)
        temporary_path = None
    except BaseException:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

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


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ManifestError(f"naive {name}")
