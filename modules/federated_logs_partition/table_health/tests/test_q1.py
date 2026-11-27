from __future__ import annotations

from datetime import datetime, timedelta, timezone

from table_health.checks import check
from table_health.checks.quick import oldest_partition_hour, q1_optimizer
from table_health.model import OptimizerRun, OptimizerState, TableRef, Verdict

NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)


def run(status, hours_ago, error=None):
    start = NOW - timedelta(hours=hours_ago)
    return OptimizerRun(start, None if status == "in_progress" else start + timedelta(minutes=20), status, error)


def state(*runs, enabled=True):
    return OptimizerState(enabled=enabled, configuration={"enabled": enabled}, runs=list(runs))


def test_no_optimizer_or_disabled_is_warn():
    assert q1_optimizer(None, NOW, has_old_data=True).verdict is Verdict.WARN
    assert q1_optimizer(state(run("completed", 1), enabled=False), NOW, has_old_data=True).verdict is Verdict.WARN


def test_failure_counts():
    assert q1_optimizer(state(run("failed", 1), run("completed", 2)), NOW, has_old_data=True) is None
    two = q1_optimizer(state(run("failed", 1), run("failed", 2), run("completed", 3)), NOW, has_old_data=True)
    assert two.verdict is Verdict.WARN and two.detail["consecutiveFailures"] == 2
    three = q1_optimizer(state(*[run("failed", h) for h in (1, 2, 2.5)]), NOW, has_old_data=True)
    assert three.verdict is Verdict.WARN
    four = q1_optimizer(state(*[run("failed", h) for h in (1, 1.5, 2, 2.5)]), NOW, has_old_data=True)
    assert four.verdict is Verdict.BLOCKED and four.detail["suspected"] is False


def test_suspension_needs_newest_failed_and_no_recent_start():
    f = q1_optimizer(state(run("failed", 4)), NOW, has_old_data=True)
    assert f.verdict is Verdict.STALLED and f.detail["suspected"] is True
    assert q1_optimizer(state(run("failed", 2)), NOW, has_old_data=True) is None


def test_in_progress_run_raises_nothing_and_is_skipped_when_counting():
    assert q1_optimizer(state(run("in_progress", 0.1)), NOW, has_old_data=True) is None
    f = q1_optimizer(state(run("in_progress", 0.1), run("failed", 1), run("failed", 2)), NOW, has_old_data=True)
    assert f.verdict is Verdict.WARN and f.detail["consecutiveFailures"] == 2 and f.detail["suspected"] is False


def test_never_run_warns_only_with_old_data():
    assert q1_optimizer(state(), NOW, has_old_data=True).verdict is Verdict.WARN
    assert q1_optimizer(state(), NOW, has_old_data=False) is None


def test_detail_carries_last_run():
    f = q1_optimizer(state(run("failed", 4)), NOW, has_old_data=True)
    assert f.detail["lastRunAt"] == (NOW - timedelta(hours=4)).isoformat()


def test_oldest_partition_hour_reads_the_manifest_list(static_table, generated_at):
    oldest = oldest_partition_hour(static_table("settled_small_files"))
    assert generated_at.timestamp() / 3600 - oldest > 39  # the generator wrote hours 37 to 40 ago


class FakeEngine:
    def __init__(self, st, readable=True):
        self.st, self.readable = st, readable

    def get_state(self, ref):
        return self.st

    def set_configuration(self, ref, configuration):
        raise AssertionError("check must not write")

    def can_read_table_location(self, ref):
        return self.readable


def test_check_with_engine_adds_q1_and_counts(static_table, generated_at):
    st = state(*[run("failed", h) for h in (5, 6, 7, 8)])
    for r in st.runs:  # move the runs onto the generator's clock
        r.started_at = generated_at - (NOW - r.started_at)
    report = check(static_table("healthy"), TableRef("d", "healthy"), FakeEngine(st), deep=False, now=generated_at)
    q1 = report.finding("Q1")
    assert q1.verdict is Verdict.BLOCKED and q1.detail["suspected"] is True
    assert report.numbers["consecutiveFailures"] == 4
    assert len(report.failed_runs) == 4
    assert report.deep is not None  # Q1 flagged the table, so the deep checks ran


def test_never_run_uses_partition_age(static_table, generated_at):
    report = check(static_table("settled_small_files"), TableRef("d", "t"), FakeEngine(state()), deep=False,
                   now=generated_at)
    assert report.finding("Q1").verdict is Verdict.WARN
