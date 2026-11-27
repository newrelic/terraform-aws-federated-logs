"""Level 2: rearm decisions and invariants R1 and R2, against a fake engine seeded from rearm_before.json."""
from __future__ import annotations

import copy
import io
import json
from datetime import timedelta

import pytest

from conftest import FIXTURES, NAMESPACE
from table_health.fixes.rearm import rearm
from table_health.model import InvariantFailed, OptimizerRun, OptimizerState, Refused, TableRef
from table_health.sinks.file import ReportStore

REARM = json.loads((FIXTURES / "optimizer_states" / "rearm_before.json").read_text())


class FakeGlue:
    """Stores the configuration it is sent and returns it on read, like UpdateTableOptimizer / GetTableOptimizer."""

    def __init__(self, configuration, runs, *, fail_on_set=None, interrupt_on_read=None, store=None):
        self.configuration = copy.deepcopy(configuration)
        self.runs = runs
        self.sent = []
        self.reads = 0
        self.fail_on_set, self.interrupt_on_read = fail_on_set, interrupt_on_read
        self.store, self.before_json_seen = store, None
        self.catalog_id = "111122223333"

    def get_state(self, ref):
        self.reads += 1
        if self.interrupt_on_read == self.reads:
            raise KeyboardInterrupt
        return OptimizerState(enabled=self.configuration["enabled"], configuration=copy.deepcopy(self.configuration),
                              runs=self.runs)

    def set_configuration(self, ref, configuration):
        if self.store is not None and self.before_json_seen is None:
            self.before_json_seen = (self.store / "optimizer" / f"{ref}.before.json").exists()
        self.sent.append(copy.deepcopy(configuration))
        if self.fail_on_set == len(self.sent):
            raise RuntimeError("simulated Glue failure")
        self.configuration = copy.deepcopy(configuration)

    def can_read_table_location(self, ref):
        return True


def suspended_runs(now):
    return [OptimizerRun(now - timedelta(hours=h), now - timedelta(hours=h) + timedelta(minutes=10), "failed",
                         "Invalid REPLACE operation") for h in (5, 6, 7, 8)]


def run(static_table, tmp_path, now, engine, table="healthy", apply=True):
    out = io.StringIO()
    store = ReportStore(str(tmp_path / "reports"))
    result = rearm(static_table(table), TableRef(NAMESPACE, table), engine, store, now=now, apply=apply,
                   run_id="r1", out=out)
    return result, out.getvalue()


@pytest.mark.parametrize("case", ["before", "unknown_future_field_case"])
def test_rearm_r1_r2(static_table, tmp_path, generated_at, case):
    before = REARM[case]
    engine = FakeGlue(before, suspended_runs(generated_at), store=tmp_path / "reports")
    result, out = run(static_table, tmp_path, generated_at, engine)
    assert [c["enabled"] for c in engine.sent] == [False, True]
    for sent in engine.sent:  # the whole configuration every time, unknown fields included
        assert {k: v for k, v in sent.items() if k != "enabled"} == {k: v for k, v in before.items() if k != "enabled"}
    assert engine.configuration == dict(before, enabled=True)  # R1 and R2
    assert engine.before_json_seen is True  # saved before the first write
    saved = json.loads((tmp_path / "reports" / "optimizer" / f"{NAMESPACE}.healthy.before.json").read_text())
    assert saved == before
    assert "re-armed" in out


def test_failure_after_disable_restores_enabled_and_exits_1(static_table, tmp_path, generated_at):
    engine = FakeGlue(REARM["before"], suspended_runs(generated_at), fail_on_set=2)
    with pytest.raises(InvariantFailed):
        run(static_table, tmp_path, generated_at, engine)
    assert engine.configuration == dict(REARM["before"], enabled=True)  # R2
    assert engine.sent[-1] == dict(REARM["before"], enabled=True)


def test_interrupt_after_disable_restores_enabled(static_table, tmp_path, generated_at, capsys):
    engine = FakeGlue(REARM["before"], suspended_runs(generated_at))
    # reads: 1 check's Q1, 2 rearm's precondition, 3 after the disable -> interrupted there
    engine.interrupt_on_read = 3
    out = io.StringIO()
    with pytest.raises(InvariantFailed):
        rearm(static_table("healthy"), TableRef(NAMESPACE, "healthy"), engine, ReportStore(str(tmp_path / "r")),
              now=generated_at, apply=True, run_id="r1", out=out)
    assert engine.configuration["enabled"] is True
    assert "aws glue update-table-optimizer" in out.getvalue()


def test_refuses_unless_suspended(static_table, tmp_path, generated_at):
    runs = [OptimizerRun(generated_at - timedelta(hours=h), None, "failed", "x") for h in (1, 2)]
    with pytest.raises(Refused) as e:
        run(static_table, tmp_path, generated_at, FakeGlue(REARM["before"], runs))
    assert "not suspended" in e.value.rule


def test_refuses_while_a_run_is_in_progress(static_table, tmp_path, generated_at):
    runs = [OptimizerRun(generated_at - timedelta(minutes=5), None, "in_progress")] + suspended_runs(generated_at)
    with pytest.raises(Refused) as e:
        run(static_table, tmp_path, generated_at, FakeGlue(REARM["before"], runs))
    assert "in progress" in e.value.rule


def test_refuses_when_another_finding_blocks_compaction(static_table, tmp_path, generated_at):
    engine = FakeGlue(REARM["before"], suspended_runs(generated_at))
    with pytest.raises(Refused) as e:
        run(static_table, tmp_path, generated_at, engine, table="dup_separate_manifests")
    assert "D1" in e.value.rule
    assert engine.sent == []


def test_dry_run_changes_nothing(static_table, tmp_path, generated_at):
    engine = FakeGlue(REARM["before"], suspended_runs(generated_at))
    _, out = run(static_table, tmp_path, generated_at, engine, apply=False)
    assert engine.sent == [] and "dry run" in out


def test_refuses_without_an_engine(static_table, tmp_path, generated_at):
    with pytest.raises(Refused) as e:
        run(static_table, tmp_path, generated_at, None)
    assert "no managed compactor" in e.value.rule
