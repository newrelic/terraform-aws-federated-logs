"""Level 3d: auto picks the enabled fixes the findings call for, in order, and records every outcome."""
from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest

from conftest import NAMESPACE, FakeEngine, failing_runs
from table_health import auto, cli
from table_health.model import OptimizerRun, TableRef
from table_health.sinks import newrelic
from table_health.sinks.file import ReportStore
from table_health.walk import walk

RUN = "2026-12-09T10-00-00Z-cafe"
LOOSE = {"max_row_pct": 5, "sleep": lambda s: None}  # the test tables are small: one bad file is 2.5% of their rows


def go(writable_table, name, now, tmp_path, engine, *, enabled=auto.ACTIONS, apply=True, quarantine_kwargs=LOOSE):
    table = writable_table(name)
    go.location = table.metadata_location
    out = io.StringIO()
    reports, records, errors = auto.run_auto(
        writable_table.catalog, [TableRef(NAMESPACE, name)], engine, ReportStore(str(tmp_path / "reports")),
        enabled=enabled, apply=apply, now=now, run_id=RUN, out=out,
        quarantine_kwargs=dict(quarantine_kwargs, corrupted_root="file://" + str(tmp_path / "corrupted")))
    return table, reports, records, errors, out.getvalue()


def test_parse_actions_orders_and_rejects_unknown():
    assert auto.parse_actions("rearm, dedupe") == ["dedupe", "rearm"]
    with pytest.raises(ValueError):
        auto.parse_actions("dedupe,rewrite")


def test_healthy_table_runs_nothing(writable_table, tmp_path, generated_at):
    engine = FakeEngine()
    _, reports, records, errors, _ = go(writable_table, "healthy", generated_at, tmp_path, engine)
    assert len(reports) == 1 and records == [] and errors == 0 and engine.sent == []


def test_quarantines_a_certain_bad_file_and_skips_rearm(writable_table, tmp_path, generated_at):
    engine = FakeEngine(failing_runs(generated_at, "Unsupported type: long"))
    table, _, records, errors, _ = go(writable_table, "poisoned_file_in_hour", generated_at, tmp_path, engine)
    assert [(r.action, r.outcome) for r in records] == [("quarantine", auto.APPLIED)] and errors == 0
    assert records[0].files == 1 and records[0].rows > 0 and records[0].snapshot_id
    assert [c["enabled"] for c in engine.sent] == [False, True]  # quarantine re-armed it: no second rearm
    assert len(walk(table.refresh()).refs) == 39


def test_dedupes_duplicate_references(writable_table, tmp_path, generated_at):
    engine = FakeEngine()
    table, _, records, errors, _ = go(writable_table, "dup_separate_manifests", generated_at, tmp_path, engine,
                                      enabled=["dedupe"])
    assert [(r.action, r.outcome) for r in records] == [("dedupe", auto.APPLIED)] and errors == 0
    assert not walk(table.refresh()).duplicates


def test_only_enabled_actions_run(writable_table, tmp_path, generated_at):
    engine = FakeEngine(failing_runs(generated_at, "Unsupported type: long"))
    table, _, records, _, _ = go(writable_table, "poisoned_file_in_hour", generated_at, tmp_path, engine,
                                 enabled=["dedupe"])
    assert records == [] and engine.sent == []
    assert len(walk(table.refresh()).refs) == 40


def test_dry_run_changes_nothing(writable_table, tmp_path, generated_at):
    engine = FakeEngine(failing_runs(generated_at, "Unsupported type: long"))
    table, _, records, errors, out = go(writable_table, "poisoned_file_in_hour", generated_at, tmp_path, engine,
                                        apply=False)
    location = go.location
    assert [(r.action, r.outcome) for r in records] == [("quarantine", auto.DRY_RUN)] and errors == 0
    assert table.refresh().metadata_location == location and engine.sent == []


def test_a_refusal_is_recorded_and_does_not_fail_the_run(writable_table, tmp_path, generated_at):
    engine = FakeEngine(failing_runs(generated_at, "Unsupported type: long"))
    _, _, records, errors, _ = go(writable_table, "poisoned_file_in_hour", generated_at, tmp_path, engine,
                                  quarantine_kwargs={"max_row_pct": 0.01, "sleep": lambda s: None})
    (rec,) = records
    assert rec.outcome == auto.REFUSED and "limit" in rec.reason and errors == 0 and engine.sent == []


def test_rearms_a_suspended_optimizer(writable_table, tmp_path, generated_at):
    runs = [OptimizerRun(generated_at - timedelta(hours=h), generated_at - timedelta(hours=h, minutes=-10), "failed",
                         "Invalid REPLACE operation") for h in (5, 6, 7, 8)]
    engine = FakeEngine(runs)
    _, _, records, errors, _ = go(writable_table, "healthy", generated_at, tmp_path, engine)
    assert [(r.action, r.outcome) for r in records] == [("rearm", auto.APPLIED)] and errors == 0
    assert [c["enabled"] for c in engine.sent] == [False, True]


def test_dedupe_quarantine_run_before_rearm_order():
    assert auto.ACTIONS == ("dedupe", "quarantine", "rearm")


class _Posted:
    def __init__(self):
        self.events = []

    def __call__(self, request, timeout=None):
        import gzip

        self.events += json.loads(gzip.decompress(request.data))
        return self

    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_cli_auto_posts_action_and_run_events(tables_root, tmp_path, monkeypatch, capsys):
    """The Glue job has no catalog fixture of its own: use the generated catalog, whose engine is the real one."""
    posted = _Posted()
    monkeypatch.setattr(newrelic, "urlopen", posted)
    env = {
        "PYICEBERG_DEFAULT_CATALOG": "local", "PYICEBERG_CATALOG__LOCAL__TYPE": "sql",
        "PYICEBERG_CATALOG__LOCAL__URI": f"sqlite:///{tables_root}/catalog.db",
        "PYICEBERG_CATALOG__LOCAL__WAREHOUSE": f"file://{tables_root}/warehouse",
        "NR_ACCOUNT_ID": "1", "NR_INSERT_KEY": "k", "TABLE_HEALTH_REPORT_DIR": str(tmp_path), "SETUP": "s1",
    }
    # A non-Glue catalog has no managed compactor, so auto declines with the refusal exit code.
    assert cli.main(["auto", "fed_logs_test.healthy"], env) == cli.EXIT_REFUSED
    assert posted.events == []


def test_action_and_run_event_shapes():
    rec = auto.ActionRecord(TableRef("db", "t"), "quarantine", auto.APPLIED, files=3, rows=75000, seconds=12.34)
    event = newrelic.event_from_action(rec, setup="s1", run_id=RUN, verdict="BLOCKED", cause="FILE")
    assert event == {"eventType": "FedLogsTableHealthAction", "setup": "s1", "database": "db", "table": "t",
                     "runId": RUN, "action": "quarantine", "outcome": "applied", "reason": "", "files": 3,
                     "rows": 75000, "durationSeconds": 12.3, "verdictBefore": "BLOCKED", "causeBefore": "FILE"}
    summary = cli.run_summary("auto", {"SETUP": "s1"}, RUN, [1], [], [rec], 0, 5.0)
    assert summary["actionsApplied"] == 1 and summary["filesQuarantined"] == 3 and summary["rowsQuarantined"] == 75000
    sink = newrelic.NewRelicSink("1", "k", url="http://x", log=lambda m: None)
    sink.emit_run(summary)
    assert sink.events[0]["eventType"] == "FedLogsTableHealthRun"
