from __future__ import annotations

from datetime import datetime, timezone

from table_health.checks import next_steps
from table_health.model import Cause, Certainty, Finding, TableRef, TableReport, Verdict

REF = TableRef("fed_logs", "logs_app")


def report(*findings, cause=Cause.NONE):
    return TableReport(run_id="r", setup="s", ref=REF, checked_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
                       findings=list(findings), cause=cause)


def d1(consistent=True, pct=0.7, rows=9412):
    return Finding("D1", Verdict.BLOCKED, "dups", Certainty.CERTAIN, files=["a"], rows=rows,
                   detail={"consistent": consistent, "extraRefs": 3, "extraRefPct": pct})


def test_d1_consistent_within_limit_suggests_dedupe_and_warns_about_counts():
    steps = next_steps(report(d1()))
    assert steps[0].splitlines()[0] == "table-health fix dedupe fed_logs.logs_app --apply"
    assert "stop counting 9,412 rows twice" in steps[0]


def test_d1_inconsistent_or_over_limit_says_do_not_fix():
    for f in (d1(consistent=False), d1(pct=16.7)):
        assert next_steps(report(f)) == ["Do not fix. Send this report to New Relic support."]


def test_q1_suspension_without_other_blockers_suggests_rearm():
    q1 = Finding("Q1", Verdict.BLOCKED, "s", detail={"suspected": True, "consecutiveFailures": 4})
    assert next_steps(report(q1)) == ["table-health fix rearm fed_logs.logs_app --apply"]
    assert "table-health fix rearm" not in " ".join(next_steps(report(q1, d1())))


def test_file_findings_with_file_cause_suggest_quarantine_with_rows():
    f1 = Finding("F1", Verdict.BLOCKED, "t", Certainty.CERTAIN, files=["s3://b/pcg-1.parquet"], rows=1840,
                 detail={"files": [{"path": "s3://b/pcg-1.parquet", "rows": 1840, "convertible": True}]})
    steps = next_steps(report(f1, cause=Cause.FILE))
    assert steps[0].splitlines()[0] == "table-health fix quarantine fed_logs.logs_app --apply --max-rows 1840"
    assert "s3://b/pcg-1.parquet" in steps[0] and "repairable by rewrite later" in steps[0]
    assert not any("quarantine" in s for s in next_steps(report(f1, cause=Cause.NONE)))


def test_infra_and_unexplained_causes():
    infra = " ".join(next_steps(report(cause=Cause.INFRA)))
    assert "optimizer role" in infra and "throttling" in infra
    assert next_steps(report(cause=Cause.UNEXPLAINED)) == [
        "Our checks did not find the cause. Send this report to New Relic support."]


def test_q3_q4_q5_and_d2_only():
    q3 = Finding("Q3", Verdict.WARN, "big", detail={"over": ["manifestBytes", "snapshotCount"]})
    text = " ".join(next_steps(report(q3)))
    assert "rewrite_manifests" in text and "snapshot-expiry setting" in text
    q4 = Finding("Q4", Verdict.WARN, "p", detail={"property": "write.parquet.page-version", "value": "v2"})
    assert "unset write.parquet.page-version" in " ".join(next_steps(report(q4)))
    q5 = Finding("Q5", Verdict.BLOCKED, "c", detail={"collisions": [["Host", "host"]]})
    assert "Host and host" in " ".join(next_steps(report(q5)))
    d2 = Finding("D2", Verdict.STALLED, "small")
    assert next_steps(report(d2)) == ["Compaction has not caught up. Check again after the next run."]
    assert next_steps(report(d2, q4)) != next_steps(report(d2))
