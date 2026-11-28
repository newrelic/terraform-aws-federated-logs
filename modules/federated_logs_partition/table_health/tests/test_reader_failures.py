"""Our own read failures are not file evidence: only corrupt bytes, a missing object or a size mismatch are."""
from __future__ import annotations

import pytest

from conftest import NAMESPACE, FakeEngine, failing_runs
from table_health.attribution import fix_gate
from table_health.checks import check, deep
from table_health.model import Cause, TableRef


class FailingIO:
    """Wraps a FileIO; reading any data file raises what S3 raises under throttling or a permission problem."""

    def __init__(self, io, error):
        self._io, self._error = io, error

    def __getattr__(self, name):
        return getattr(self._io, name)

    def new_input(self, location):
        inner = self._io.new_input(location)
        if not location.endswith(".parquet"):
            return inner
        error = self._error

        class Failing:
            def __len__(self):
                raise error

            def open(self, seekable=True):
                raise error

            def exists(self):
                return True

        return Failing()


ERRORS = [
    PermissionError("When reading information for key 'x': AWS Error ACCESS_DENIED during HeadObject operation"),
    OSError("When reading information for key 'x': AWS Error SLOW_DOWN during HeadObject operation"),
    TimeoutError("timed out"),
]


@pytest.fixture
def failing_healthy(static_table):
    def make(error):
        table = static_table("healthy")
        table.io = FailingIO(table.io, error)
        return table

    return make


@pytest.mark.parametrize("error", ERRORS, ids=["access-denied", "slow-down", "timeout"])
def test_reader_errors_are_not_f3(failing_healthy, generated_at, error):
    table = failing_healthy(error)
    report = check(table, TableRef(NAMESPACE, "healthy"), FakeEngine(failing_runs(generated_at, "SlowDown")),
                   deep=True, now=generated_at)
    assert report.finding("F3") is None
    assert report.deep["coverage"] == "partial"
    assert report.deep["footerErrors"] == report.deep["footerCandidates"] > 0


@pytest.mark.parametrize("fixture,readable", [("s3_access_denied", False), ("slowdown", True)])
def test_reader_errors_never_make_a_file_cause(failing_healthy, generated_at, fixture, readable):
    """The reviewer's trap: before the fix these gave FILE and BOTH, with 24 healthy files cleared for quarantine."""
    error_text = {"s3_access_denied": "S3 Access Denied Error", "slowdown": "SlowDown: Please reduce your request rate"}
    engine = FakeEngine(failing_runs(generated_at, error_text[fixture]), readable=readable)
    report = check(failing_healthy(ERRORS[0]), TableRef(NAMESPACE, "healthy"), engine, deep=True, now=generated_at)
    assert report.cause not in (Cause.FILE, Cause.BOTH)
    assert fix_gate(report.cause, report.findings).quarantine_files == []


def test_a_bug_in_our_schema_checks_is_not_f3(static_table, generated_at, monkeypatch):
    def broken(*a, **k):
        raise ValueError("arrow schema has 7 leaves, parquet footer has 6")

    monkeypatch.setattr(deep, "top_level_leaves", broken)
    report = check(static_table("poisoned_file_in_hour"), TableRef(NAMESPACE, "p"), None, deep=True, now=generated_at)
    assert report.finding("F3") is None
    assert report.deep["coverage"] == "partial"


def test_corrupt_bytes_and_size_mismatch_stay_certain_f3(static_table, generated_at):
    f3 = check(static_table("truncated_parquet"), TableRef(NAMESPACE, "t"), None, deep=True,
               now=generated_at).finding("F3")
    assert len(f3.files) == 1
    reasons = f3.detail["files"][0]["reasons"]
    assert any(r.startswith("size") for r in reasons) and any(r.startswith("footer") for r in reasons)


def test_a_failing_location_check_is_unexplained_not_a_crash(static_table, generated_at):
    class Unsure(FakeEngine):
        def can_read_table_location(self, ref):
            raise RuntimeError("SimulatePrincipalPolicy throttled")

    report = check(static_table("healthy"), TableRef(NAMESPACE, "healthy"),
                   Unsure(failing_runs(generated_at, "S3 Access Denied Error")), deep=True, now=generated_at)
    assert report.cause is Cause.UNEXPLAINED
