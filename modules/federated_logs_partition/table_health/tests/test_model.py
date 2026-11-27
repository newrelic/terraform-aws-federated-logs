from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from table_health.cli import new_run_id
from table_health.model import Cause, Certainty, Finding, TableRef, TableReport, Verdict, worst

NOW = datetime(2026, 11, 27, 9, 17, 3, tzinfo=timezone.utc)


def test_verdict_order_and_rank():
    assert [v.name for v in sorted(Verdict)] == ["HEALTHY", "WARN", "STALLED", "BLOCKED"]
    assert [int(v) for v in sorted(Verdict)] == [0, 1, 2, 3]


def test_worst_of_none_is_healthy():
    assert worst([]) is Verdict.HEALTHY
    assert worst([Verdict.WARN, Verdict.BLOCKED, Verdict.STALLED]) is Verdict.BLOCKED


def test_table_ref_parse():
    assert TableRef.parse("fed_logs.logs_app") == TableRef("fed_logs", "logs_app")
    assert str(TableRef("fed_logs", "logs_app")) == "fed_logs.logs_app"
    for bad in ("fed_logs", ".t", "db.", ""):
        with pytest.raises(ValueError):
            TableRef.parse(bad)


def test_report_verdict_is_worst_finding():
    report = TableReport(run_id="r", setup="s", ref=TableRef("d", "t"), checked_at=NOW)
    assert report.verdict is Verdict.HEALTHY
    report.findings.append(Finding("Q4", Verdict.WARN, "x", Certainty.SUSPECTED))
    report.findings.append(Finding("D1", Verdict.BLOCKED, "y", Certainty.CERTAIN))
    assert report.verdict is Verdict.BLOCKED


def test_report_json_shape():
    report = TableReport(
        run_id="2026-11-27T09-17-03Z-a1b2", setup="acme", ref=TableRef("fed_logs", "logs_app"), checked_at=NOW,
        findings=[Finding("D1", Verdict.BLOCKED, "3 files are referenced more than once (0.7% of references).",
                          Certainty.CERTAIN, files=["s3://b/pcg-a.parquet"], rows=9412,
                          detail={"extraRefs": 3, "consistent": True})],
        cause=Cause.FILE, next_steps=["table-health fix dedupe fed_logs.logs_app --apply"],
    )
    doc = report.to_json()
    assert list(doc) == ["schema", "runId", "setup", "table", "checkedAt", "verdict", "cause", "causeConfirmed",
                         "findings", "numbers", "nextSteps"]
    assert doc["schema"] == 1
    assert doc["table"] == "fed_logs.logs_app"
    assert doc["checkedAt"] == "2026-11-27T09:17:03Z"
    assert doc["verdict"] == "BLOCKED"
    assert doc["cause"] == "FILE"
    assert doc["causeConfirmed"] is False
    assert doc["findings"] == [{"code": "D1", "verdict": "BLOCKED", "certainty": "certain",
                                "summary": "3 files are referenced more than once (0.7% of references).",
                                "files": ["s3://b/pcg-a.parquet"], "rows": 9412,
                                "detail": {"extraRefs": 3, "consistent": True}}]
    assert list(doc["numbers"]) == ["hoursSinceReplace", "consecutiveFailures", "extraRefs", "manifestCount",
                                    "manifestBytes", "metadataBytes", "snapshotCount", "quarantinedFiles",
                                    "quarantinedRows"]


def test_report_json_adds_deep_block_only_when_deep_ran():
    report = TableReport(run_id="r", setup="s", ref=TableRef("d", "t"), checked_at=NOW)
    assert "deep" not in report.to_json()
    report.deep = {"coverage": "complete"}
    assert report.to_json()["deep"] == {"coverage": "complete"}


def test_run_id_format():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ-[0-9a-f]{4}", new_run_id(NOW))
    assert new_run_id(NOW, rand="a1b2") == "2026-11-27T09-17-03Z-a1b2"
