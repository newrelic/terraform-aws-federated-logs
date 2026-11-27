from __future__ import annotations

import io
from datetime import datetime, timezone

from table_health.model import Cause, Certainty, Finding, TableRef, TableReport, Verdict
from table_health.sinks.stdout import StdoutSink, render_text


def _report():
    return TableReport(
        run_id="r", setup="acme", ref=TableRef("fed_logs", "logs_app"),
        checked_at=datetime(2026, 11, 27, tzinfo=timezone.utc), cause=Cause.FILE,
        findings=[Finding("D1", Verdict.BLOCKED, "3 files referenced twice.", Certainty.CERTAIN),
                  Finding("Q4", Verdict.WARN, "Property set.", Certainty.SUSPECTED)],
        next_steps=["table-health fix dedupe fed_logs.logs_app --apply"],
        notes=["Q2: insufficient history"],
    )


def test_render_text_shows_verdict_findings_and_next_steps():
    text = render_text(_report())
    first = text.splitlines()[0]
    assert "fed_logs.logs_app" in first and "BLOCKED" in first and "cause: FILE" in first
    assert "  D1  3 files referenced twice." in text
    assert "  Q4  Property set." in text
    assert "1. table-health fix dedupe fed_logs.logs_app --apply" in text
    assert "Q2: insufficient history" in text


def test_stdout_sink_writes_one_block_per_report():
    out = io.StringIO()
    sink = StdoutSink(out)
    sink.emit(_report())
    sink.emit(_report())
    assert out.getvalue().count("fed_logs.logs_app") >= 2
