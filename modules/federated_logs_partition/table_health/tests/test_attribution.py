"""Level 3b: attribution, the fix gate and causeConfirmed."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import FIXTURES, TEST_Q3_THRESHOLDS
from table_health.attribution import (
    ERROR_CLASSES,
    cause_confirmed,
    classify,
    failed_runs_since_last_replace,
    fix_gate,
)
from table_health.checks import check
from table_health.checks.quick import SnapshotInfo
from table_health.model import Cause, OptimizerRun, OptimizerState, TableRef, Verdict


class FakeEngine:
    def __init__(self, runs, readable=True):
        self.state = OptimizerState(enabled=True, configuration={"enabled": True, "roleArn": "r"}, runs=runs)
        self.readable = readable
        self.location_checks = 0

    def get_state(self, ref):
        return self.state

    def set_configuration(self, ref, configuration):
        raise AssertionError("check must not write")

    def can_read_table_location(self, ref):
        self.location_checks += 1
        return self.readable


def failed_runs(name, now):
    """The fixture's runs, moved onto `now` (the generated tables' clock)."""
    doc = json.loads((FIXTURES / "failed_runs" / f"{name}.json").read_text())
    shift = now - datetime.fromisoformat(doc["generated_at"])
    return [OptimizerRun(datetime.fromisoformat(r["startTimestamp"]) + shift,
                         datetime.fromisoformat(r["endTimestamp"]) + shift, r["eventType"], r["error"])
            for r in doc["list_table_optimizer_runs"]["TableOptimizerRuns"]]


@pytest.mark.parametrize("cls,patterns,needs", ERROR_CLASSES)
def test_every_error_class_row_classifies(cls, patterns, needs):
    samples = {
        "DUPLICATE_REFS": ["Invalid REPLACE operation: 55578146 added records > 55474017 replaced records",
                           "Compaction was cancelled by a safety check before it changed the table, because "
                           "committing it could have added duplicate rows. Your table data is unchanged."],
        "TYPE_MISMATCH": ["UnsupportedOperationException: Unsupported type: long",
                          "java.lang.ClassCastException: class UTF8String cannot be cast to class java.lang.Long"],
        "COLUMN_COLLISION": ["IllegalArgumentException: Multiple entries with same key: Host=1 and host=2"],
        "UNREADABLE": ["S3 Access Denied Error", "AccessDenied", "NoSuchKey: gone", "java.io.EOFException",
                       "expected magic number", "is not a Parquet file", "Could not read footer for file"],
        "INFRA": ["SlowDown: Please reduce your request rate", "Throttling: rate", "Rate exceeded", "Read timed out",
                  "java.lang.OutOfMemoryError", "Container killed by YARN", "ExecutorLostFailure (executor 3)",
                  "Container exited with a non-zero exit code 137"],
    }[cls]
    for text in samples:
        assert classify(text) == cls, text
        assert classify(text.upper()) == cls, text


def test_recorded_glue_texts():
    assert classify("Unsupported operation invoked") == "TYPE_MISMATCH"
    assert classify("Internal Error") == "UNKNOWN"  # a truncated file and memory pressure both report this


def test_unknown_text_and_word_boundaries():
    assert classify("Something we have never seen before") == "UNKNOWN"
    assert classify("Unsupported Parquet page version: 1") == "UNKNOWN"
    assert classify("the geofence thereof") == "UNKNOWN"  # EOF must not match inside a word
    assert classify(None) == "UNKNOWN"


# The spec's failed-run table: (fixture, table, can_read_table_location, cause, dedupe allowed, quarantine allowed)
ROWS = [
    ("invalid_replace", "dup_separate_manifests", True, Cause.FILE, True, False),
    ("glue_duplicate_safety_check", "dup_separate_manifests", True, Cause.FILE, True, False),
    ("glue_duplicate_safety_check", "healthy", True, Cause.UNEXPLAINED, False, False),
    ("glue_unsupported_operation", "type_mismatch_unconvertible", True, Cause.FILE, False, True),
    ("glue_unsupported_operation", "rle_page_version_v2", True, Cause.UNEXPLAINED, False, False),
    ("glue_internal_error", "truncated_parquet", True, Cause.FILE, False, True),
    ("glue_internal_error", "duplicate_column_file", True, Cause.FILE, False, True),
    ("glue_internal_error", "healthy", True, Cause.UNEXPLAINED, False, False),
    ("unsupported_type_long", "type_mismatch_unconvertible", True, Cause.FILE, False, True),
    ("multiple_entries_same_key", "case_collision_columns", True, Cause.FILE, False, False),
    ("s3_access_denied", "truncated_parquet", True, Cause.FILE, False, True),
    ("s3_access_denied", "healthy", False, Cause.INFRA, False, False),
    ("s3_access_denied", "healthy", True, Cause.UNEXPLAINED, False, False),
    ("slowdown", "healthy", True, Cause.INFRA, False, False),
    ("slowdown", "truncated_parquet", True, Cause.BOTH, False, True),
    ("unsupported_type_long", "healthy", True, Cause.UNEXPLAINED, False, False),
    ("never_seen", "healthy", True, Cause.UNEXPLAINED, False, False),
    ("unsupported_page_version", "rle_page_version_v2", True, Cause.UNEXPLAINED, False, False),
]


@pytest.mark.parametrize("fixture,name,readable,cause,dedupe,quarantine", ROWS,
                         ids=[f"{r[0]}-{r[1]}-{'read' if r[2] else 'noread'}" for r in ROWS])
def test_failed_run_table(static_table, generated_at, fixture, name, readable, cause, dedupe, quarantine):
    engine = FakeEngine(failed_runs(fixture, generated_at), readable)
    report = check(static_table(name), TableRef("fed_logs_test", name), engine, deep=False, now=generated_at)
    assert report.cause is cause, report.attribution
    gate = fix_gate(report.cause, report.findings)
    assert gate.dedupe is dedupe
    assert bool(gate.quarantine_files) is quarantine
    if quarantine:
        files = {p for f in report.findings if f.code in ("F1", "F2", "F3") for p in f.files}
        assert set(gate.quarantine_files) == files


def test_infra_needs_complete_footer_coverage(static_table, generated_at):
    engine = FakeEngine(failed_runs("slowdown", generated_at))
    report = check(static_table("healthy"), TableRef("d", "healthy"), engine, deep=False, now=generated_at,
                   max_footer_reads=1)
    assert report.deep["coverage"] == "partial"
    assert report.cause is Cause.UNEXPLAINED


def test_q3_with_failures_and_nothing_else_is_resource_limits(static_table, generated_at):
    engine = FakeEngine(failed_runs("never_seen", generated_at))
    report = check(static_table("bloat_large_manifests"), TableRef("d", "t"), engine, deep=False, now=generated_at,
                   thresholds=TEST_Q3_THRESHOLDS)
    assert report.cause is Cause.INFRA and report.attribution.resource_limits is True
    assert report.finding("Q3").verdict is Verdict.BLOCKED


def test_q3_alone_never_blocks(static_table, generated_at):
    report = check(static_table("bloat_large_manifests"), TableRef("d", "t"), FakeEngine([]), deep=False,
                   now=generated_at, thresholds=TEST_Q3_THRESHOLDS)
    assert report.finding("Q3").verdict is Verdict.WARN and report.cause is Cause.NONE


def test_no_engine_means_no_cause_and_no_cause_fixes(static_table, generated_at):
    report = check(static_table("truncated_parquet"), TableRef("d", "t"), None, deep=True, now=generated_at)
    assert report.cause is Cause.NONE
    assert fix_gate(report.cause, report.findings).quarantine_files == []


def test_dedupe_gate_allows_cause_none(static_table, generated_at):
    report = check(static_table("dup_separate_manifests"), TableRef("d", "t"), None, deep=True, now=generated_at)
    assert fix_gate(report.cause, report.findings).dedupe is True
    for name in ("dup_inconsistent", "dup_over_cap"):
        report = check(static_table(name), TableRef("d", "t"), None, deep=True, now=generated_at)
        gate = fix_gate(report.cause, report.findings)
        assert gate.dedupe is False and gate.reasons


NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)


def snap(i, hours_ago, op, **props):
    return SnapshotInfo(i, NOW - timedelta(hours=hours_ago), op, props)


def test_failed_runs_since_last_replace():
    runs = [OptimizerRun(NOW - timedelta(hours=h), None, s, "e") for h, s in ((1, "failed"), (3, "failed"), (5, "completed"))]
    snaps = [snap(1, 0.5, "append"), snap(2, 2, "replace"), snap(3, 6, "append")]
    assert [int((NOW - r.started_at).total_seconds() // 3600) for r in failed_runs_since_last_replace(runs, snaps)] == [1]
    assert len(failed_runs_since_last_replace(runs, [snap(1, 0.5, "append")])) == 2


def test_cause_confirmed():
    ours = {"nr.table-health.action": "dedupe", "nr.table-health.run-id": "r"}
    assert cause_confirmed([snap(3, 1, "replace"), snap(2, 2, "overwrite", **ours), snap(1, 3, "append")]) is True
    assert cause_confirmed([snap(3, 1, "overwrite", **ours), snap(2, 2, "replace")]) is False
    assert cause_confirmed([snap(1, 1, "replace")]) is False


def test_attribution_checks_location_only_for_unreadable_class(static_table, generated_at):
    engine = FakeEngine(failed_runs("invalid_replace", generated_at))
    check(static_table("dup_separate_manifests"), TableRef("d", "t"), engine, deep=False, now=generated_at)
    assert engine.location_checks == 0
