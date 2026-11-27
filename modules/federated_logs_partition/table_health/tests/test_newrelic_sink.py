from __future__ import annotations

import gzip
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from table_health.model import Cause, Certainty, Finding, TableRef, TableReport, Verdict
from table_health.sinks import newrelic
from table_health.sinks.newrelic import EVENT_TYPE, NewRelicSink, endpoint, event_from_report

ATTRIBUTES = {"eventType", "setup", "database", "table", "runId", "verdict", "verdictRank", "findings", "cause",
              "causeConfirmed", "hoursSinceReplace", "consecutiveFailures", "extraRefs", "manifestCount",
              "manifestBytes", "metadataBytes", "snapshotCount", "quarantinedFiles", "quarantinedRows"}


def report():
    r = TableReport(run_id="2026-11-27T09-17-03Z-a1b2", setup="acme", ref=TableRef("fed_logs", "logs_app"),
                    checked_at=datetime(2026, 11, 27, tzinfo=timezone.utc), cause=Cause.FILE,
                    findings=[Finding("D1", Verdict.BLOCKED, "dups", Certainty.CERTAIN, files=["s3://b/x/pcg-1.parquet"],
                                      detail={"files": [{"path": "s3://b/x/pcg-1.parquet"}]}),
                              Finding("Q1", Verdict.WARN, "two failures")],
                    next_steps=["table-health fix dedupe fed_logs.logs_app --apply"])
    r.numbers.update(hoursSinceReplace=31, consecutiveFailures=4, extraRefs=3)
    r.notes.append("Q2: insufficient history")
    return r


def test_event_has_exactly_the_spec_attributes():
    ev = event_from_report(report())
    assert set(ev) == ATTRIBUTES
    assert ev["eventType"] == EVENT_TYPE == "FedLogsTableHealth"
    assert (ev["setup"], ev["database"], ev["table"]) == ("acme", "fed_logs", "logs_app")
    assert ev["verdict"] == "BLOCKED" and ev["verdictRank"] == 3
    assert ev["findings"] == "D1,Q1" and ev["cause"] == "FILE" and ev["causeConfirmed"] is False
    assert ev["extraRefs"] == 3 and ev["hoursSinceReplace"] == 31


def test_event_holds_no_paths():
    for value in event_from_report(report()).values():
        assert "/" not in str(value) and "s3:" not in str(value)


def test_unknown_numbers_are_left_out():
    r = report()
    r.numbers["hoursSinceReplace"] = None
    assert "hoursSinceReplace" not in event_from_report(r)


def test_endpoints():
    assert endpoint("123", "US") == "https://insights-collector.newrelic.com/v1/accounts/123/events"
    assert endpoint("123", "EU") == "https://insights-collector.eu01.nr-data.net/v1/accounts/123/events"
    with pytest.raises(ValueError):
        endpoint("123", "MARS")


class _Recorder(BaseHTTPRequestHandler):
    received = []
    status = 200

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((dict(self.headers), body))
        self.send_response(type(self).status)
        self.end_headers()
        self.wfile.write(b'{"success":true}')

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Recorder.received, _Recorder.status = [], 200
    httpd = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, f"http://127.0.0.1:{httpd.server_port}/v1/accounts/123/events"
    httpd.shutdown()


def test_posts_one_gzip_array_with_the_api_key(server):
    _, url = server
    sink = NewRelicSink("123", "secret-key", url=url)
    sink.emit(report())
    sink.emit(report())
    assert sink.close() is True
    ((headers, body),) = _Recorder.received
    assert headers["Api-Key"] == "secret-key"
    assert headers["Content-Encoding"] == "gzip"
    events = json.loads(gzip.decompress(body))
    assert len(events) == 2 and events[0]["eventType"] == "FedLogsTableHealth"


def test_a_failed_post_is_logged_not_raised(server):
    _, url = server
    _Recorder.status = 500
    logged = []
    sink = NewRelicSink("123", "k", url=url, log=logged.append)
    sink.emit(report())
    assert sink.close() is False
    assert "New Relic" in logged[0] and "500" in logged[0]


def test_a_connection_error_is_logged_not_raised():
    logged = []
    sink = NewRelicSink("123", "k", url="http://127.0.0.1:9/nothing", log=logged.append, timeout=2)
    sink.emit(report())
    assert sink.close() is False and logged


def test_the_key_never_reaches_the_log(server):
    _, url = server
    _Recorder.status = 403
    logged = []
    sink = NewRelicSink("123", "do-not-print-me", url=url, log=logged.append)
    sink.emit(report())
    sink.close()
    assert all("do-not-print-me" not in line for line in logged)


def test_check_exits_0_when_the_post_fails(tables_root, monkeypatch, capsys):
    from test_cli_check import catalog_env

    from table_health.cli import main

    def broken(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr(newrelic, "urlopen", broken)
    env = catalog_env(tables_root, NR_ACCOUNT_ID="123", NR_INSERT_KEY="k", NR_REGION="US")
    assert main(["check", "fed_logs_test.healthy"], env) == 0
    assert "New Relic event post failed" in capsys.readouterr().err
