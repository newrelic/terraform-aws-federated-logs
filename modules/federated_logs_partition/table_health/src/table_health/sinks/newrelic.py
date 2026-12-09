"""One FedLogsTableHealth custom event per table, posted to the New Relic Event API as one gzip JSON array."""
from __future__ import annotations

import gzip
import json
import sys
from typing import Callable, List, Optional
from urllib.request import Request, urlopen

from ..model import TableReport

EVENT_TYPE = "FedLogsTableHealth"
ACTION_EVENT_TYPE = "FedLogsTableHealthAction"
RUN_EVENT_TYPE = "FedLogsTableHealthRun"
_ENDPOINTS = {
    "US": "https://insights-collector.newrelic.com/v1/accounts/{}/events",
    "EU": "https://insights-collector.eu01.nr-data.net/v1/accounts/{}/events",
}
_MAX_EVENTS_PER_POST = 1000


def endpoint(account_id: str, region: str = "US") -> str:
    try:
        return _ENDPOINTS[region.upper()].format(account_id)
    except KeyError:
        raise ValueError(f"unknown New Relic region {region!r}; expected US or EU")


def event_from_report(report: TableReport) -> dict:
    """The event carries identity, verdict, cause and numbers only: never paths, error text or row contents."""
    event = {
        "eventType": EVENT_TYPE,
        "setup": report.setup,
        "database": report.ref.database,
        "table": report.ref.table,
        "runId": report.run_id,
        "verdict": report.verdict.name,
        "verdictRank": int(report.verdict),
        "findings": ",".join(f.code for f in report.findings),
        "cause": report.cause.value,
        "causeConfirmed": report.cause_confirmed,
    }
    event.update({k: v for k, v in report.numbers.items() if v is not None})
    return event


def event_from_action(record, *, setup: str, run_id: str, verdict: str = "", cause: str = "") -> dict:
    """One fix attempt. `reason` is a refusal rule or an exception class and message, never a path or row."""
    return {
        "eventType": ACTION_EVENT_TYPE,
        "setup": setup,
        "database": record.ref.database,
        "table": record.ref.table,
        "runId": run_id,
        "action": record.action,
        "outcome": record.outcome,
        "reason": record.reason[:250],
        "files": record.files,
        "rows": record.rows,
        "durationSeconds": round(record.seconds, 1),
        "verdictBefore": verdict,
        "causeBefore": cause,
    }


def _stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


class NewRelicSink:
    def __init__(self, account_id: str, insert_key: str, region: str = "US", *, url: Optional[str] = None,
                 log: Callable[[str], None] = _stderr, timeout: float = 30):
        self.url = url or endpoint(account_id, region)
        self._key = insert_key
        self.log, self.timeout = log, timeout
        self.events: List[dict] = []

    def emit(self, report: TableReport) -> None:
        self.events.append(event_from_report(report))

    def emit_action(self, record, *, setup: str, run_id: str, verdict: str = "", cause: str = "") -> None:
        self.events.append(event_from_action(record, setup=setup, run_id=run_id, verdict=verdict, cause=cause))

    def emit_run(self, summary: dict) -> None:
        """Job-level numbers: one event per run, so a missing event (the job did not run) is itself an alert."""
        self.events.append({"eventType": RUN_EVENT_TYPE, **summary})

    def close(self) -> bool:
        """Post every buffered event. A failure is logged and returned, never raised: losing an event must not
        fail the job."""
        ok = True
        while self.events:
            batch, self.events = self.events[:_MAX_EVENTS_PER_POST], self.events[_MAX_EVENTS_PER_POST:]
            ok = self._post(batch) and ok
        return ok

    def _post(self, events: List[dict]) -> bool:
        request = Request(self.url, data=gzip.compress(json.dumps(events).encode()), method="POST",
                          headers={"Api-Key": self._key, "Content-Type": "application/json",
                                   "Content-Encoding": "gzip"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status = response.status
        except Exception as e:
            self.log(f"New Relic event post failed: {type(e).__name__}: {getattr(e, 'code', '') or e}")
            return False
        if not 200 <= status < 300:
            self.log(f"New Relic event post failed: HTTP {status}")
            return False
        return True
