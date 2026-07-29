from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from session_recall.experiment.models import ArtifactSpec, ManifestError, sha256_path
from session_recall.experiment.provenance import (
    cut_jsonl,
    parse_rfc3339,
    validate_artifact_times,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "experiment" / "causal-input.jsonl.fixture"
T0 = datetime(2026, 7, 21, 13, 27, 30, tzinfo=timezone.utc)


def test_cut_jsonl_excludes_target_prompt_and_future_records(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_bytes(FIXTURE.read_bytes())
    destination = tmp_path / "cut.jsonl"

    report = cut_jsonl(
        source,
        destination,
        t0=T0,
        timestamp_pointer=("timestamp",),
        recorded_pointer=("recorded_at",),
    )

    expected = (
        b'{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:29Z","v":"old"}\n'
    )
    assert destination.read_bytes() == expected
    assert (report.included, report.excluded) == (1, 2)
    assert report.source_sha256 == sha256_path(source)
    assert report.output_sha256 == sha256_path(destination)
    assert report.first_recorded_time == datetime(2026, 7, 21, 13, 27, 29, tzinfo=timezone.utc)
    assert report.last_recorded_time == datetime(2026, 7, 21, 13, 27, 31, tzinfo=timezone.utc)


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
            t0=T0,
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
            t0=T0,
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


def test_cut_rejects_recorded_time_that_moves_backwards(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":"2026-07-21T13:27:28Z","recorded_at":"2026-07-21T13:27:29Z"}\n'
        '{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:28Z"}\n'
    )

    with pytest.raises(ManifestError, match="recorded time moved backwards"):
        cut_jsonl(
            source,
            tmp_path / "cut.jsonl",
            t0=T0,
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


def test_parse_rfc3339_normalizes_offsets_and_rejects_naive_values():
    assert parse_rfc3339("2026-07-21T15:27:29+02:00") == datetime(
        2026, 7, 21, 13, 27, 29, tzinfo=timezone.utc
    )
    with pytest.raises(ManifestError, match="naive timestamp"):
        parse_rfc3339("2026-07-21T13:27:29")


def test_validate_artifact_times_requires_both_times_before_t0():
    spec = ArtifactSpec(
        artifact_id="C01-A01",
        relpath="a.json",
        kind="evidence",
        placement="task",
        sha256="0" * 64,
        provenance_id="PV-C01-A01",
        source_version_sha256="1" * 64,
        available_in=frozenset({"R0"}),
        temporal_class="pre_t0",
        valid_time=T0 - timedelta(seconds=1),
        recorded_time=T0,
        source_adapter="opaque-file-v1",
    )

    with pytest.raises(ManifestError, match="recorded time is not before T0"):
        validate_artifact_times(spec, T0)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_cut_rejects_non_finite_json_constants(tmp_path, constant):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":' + constant + ',"recorded_at":"2026-07-21T13:27:29Z"}\n'
    )

    with pytest.raises(ManifestError, match="invalid JSON"):
        cut_jsonl(
            source,
            tmp_path / "cut.jsonl",
            t0=T0,
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


def test_parse_rfc3339_rejects_fractional_seconds_beyond_microseconds():
    with pytest.raises(ManifestError, match="fractional seconds"):
        parse_rfc3339("2026-07-21T13:27:29.1234567Z")


def test_cut_preserves_existing_destination_when_late_source_record_is_invalid(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:29Z"}\n'
        '{"timestamp":"2026-07-21T13:27:29Z"}\n'
    )
    destination = tmp_path / "cut.jsonl"
    destination.write_bytes(b"existing destination\n")

    with pytest.raises(ManifestError, match="recorded_at"):
        cut_jsonl(
            source,
            destination,
            t0=T0,
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )

    assert destination.read_bytes() == b"existing destination\n"
    assert not list(tmp_path.glob(".cut.jsonl.*.tmp"))


def test_cut_rejects_naive_t0(tmp_path):
    source = tmp_path / "source.jsonl"
    source.write_text(
        '{"timestamp":"2026-07-21T13:27:29Z","recorded_at":"2026-07-21T13:27:29Z"}\n'
    )

    with pytest.raises(ManifestError, match="naive T0"):
        cut_jsonl(
            source,
            tmp_path / "cut.jsonl",
            t0=datetime(2026, 7, 21, 13, 27, 30),
            timestamp_pointer=("timestamp",),
            recorded_pointer=("recorded_at",),
        )


@pytest.mark.parametrize("time_field", ["valid_time", "recorded_time"])
def test_validate_artifact_times_rejects_naive_artifact_times(time_field):
    times = {
        "valid_time": T0 - timedelta(seconds=1),
        "recorded_time": T0 - timedelta(seconds=1),
    }
    times[time_field] = datetime(2026, 7, 21, 13, 27, 29)
    spec = ArtifactSpec(
        artifact_id="C01-A01",
        relpath="a.json",
        kind="evidence",
        placement="task",
        sha256="0" * 64,
        provenance_id="PV-C01-A01",
        source_version_sha256="1" * 64,
        available_in=frozenset({"R0"}),
        temporal_class="pre_t0",
        source_adapter="opaque-file-v1",
        **times,
    )

    with pytest.raises(ManifestError, match=f"naive {time_field.replace('_', ' ')}"):
        validate_artifact_times(spec, T0)
