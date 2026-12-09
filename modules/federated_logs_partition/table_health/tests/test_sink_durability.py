"""A failure in one sink, a timeout or an interrupt must not lose what the run already checked."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from test_cli_check import catalog_env

from table_health import cli
from table_health.model import TableRef, TableReport
from table_health.sinks import newrelic
from table_health.sinks.file import FileSink, ReportStore


def _report(name):
    return TableReport(run_id="r", setup="s", ref=TableRef("d", name), checked_at=datetime(2026, 11, 27, tzinfo=timezone.utc))


def test_file_sink_writes_after_each_table(tmp_path):
    sink = FileSink(ReportStore(str(tmp_path)))
    sink.emit(_report("a"))
    assert [r["table"] for r in json.loads((tmp_path / "report.json").read_text())] == ["d.a"]
    sink.emit(_report("b"))
    assert [r["table"] for r in json.loads((tmp_path / "report.json").read_text())] == ["d.a", "d.b"]
    assert "d.b" in (tmp_path / "report.md").read_text()


class _Posted:
    def __init__(self):
        self.events = []

    def __call__(self, request, timeout):
        import gzip

        self.events += json.loads(gzip.decompress(request.data))

        class Response:
            status = 202

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Response()


def test_events_are_posted_when_the_report_write_fails(tables_root, tmp_path, monkeypatch, capsys):
    posted = _Posted()
    monkeypatch.setattr(newrelic, "urlopen", posted)

    def broken_write(self, relpath, data):
        raise OSError("AWS Error ACCESS_DENIED during PutObject")

    monkeypatch.setattr(ReportStore, "write_bytes", broken_write)
    env = catalog_env(tables_root, NR_ACCOUNT_ID="1", NR_INSERT_KEY="k", TABLE_HEALTH_REPORT_DIR=str(tmp_path))
    code = cli.main(["check", "fed_logs_test.healthy"], env)
    assert [e["table"] for e in posted.events if e["eventType"] == "FedLogsTableHealth"] == ["healthy"]
    assert [e["tablesChecked"] for e in posted.events if e["eventType"] == "FedLogsTableHealthRun"] == [1]
    assert code == cli.EXIT_INVARIANT and "report" in capsys.readouterr().err


def test_an_interrupt_still_flushes_the_tables_already_checked(tables_root, tmp_path, monkeypatch, capsys):
    posted = _Posted()
    monkeypatch.setattr(newrelic, "urlopen", posted)
    from table_health import checks

    real_check, calls = checks.check, []

    def check_then_interrupt(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt("signal 15")
        return real_check(*a, **k)

    monkeypatch.setattr(checks, "check", check_then_interrupt)
    env = catalog_env(tables_root, NR_ACCOUNT_ID="1", NR_INSERT_KEY="k", TABLE_HEALTH_REPORT_DIR=str(tmp_path))
    code = cli.main(["check", "fed_logs_test"], env)
    assert code == cli.EXIT_INVARIANT
    assert len([e for e in posted.events if e["eventType"] == "FedLogsTableHealth"]) == 1
    (run_dir,) = (tmp_path / "table-health").iterdir()
    assert len(json.loads((run_dir / "report.json").read_text())) == 1
