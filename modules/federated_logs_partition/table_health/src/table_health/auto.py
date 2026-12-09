"""auto: check one table, then run the opt-in fixes the findings call for.

Each fix keeps its own gates (certain evidence, 10% extra references, row and file limits, optimizer restored on
every path). This module only decides which fixes to try, in which order, and records what happened. A refusal is
an outcome, not an error; only a failed invariant fails the run.
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional, Sequence

from .attribution import FILE_FINDINGS
from .checks import check
from .model import InvariantFailed, Refused, TableRef, TableReport, Verdict

ACTIONS = ("dedupe", "quarantine", "rearm")  # the order they run in: metadata-only first, rearm last

APPLIED, DRY_RUN, SKIPPED, REFUSED, FAILED = "applied", "dry_run", "skipped", "refused", "failed"


@dataclass
class ActionRecord:
    ref: TableRef
    action: str
    outcome: str
    reason: str = ""
    files: int = 0
    rows: int = 0
    snapshot_id: Optional[int] = None
    seconds: float = 0.0

    def to_json(self) -> dict:
        return {"table": str(self.ref), "action": self.action, "outcome": self.outcome, "reason": self.reason,
                "files": self.files, "rows": self.rows, "snapshotId": self.snapshot_id,
                "seconds": round(self.seconds, 1)}


def parse_actions(text: str) -> List[str]:
    wanted = [a.strip() for a in text.split(",") if a.strip()]
    unknown = [a for a in wanted if a not in ACTIONS]
    if unknown or not wanted:
        raise ValueError(f"expected a comma-separated list of {', '.join(ACTIONS)}, got {text!r}")
    return [a for a in ACTIONS if a in wanted]


def wanted_actions(report: TableReport, enabled: Sequence[str]) -> List[str]:
    """The enabled fixes the report's findings call for, in run order."""
    if report.verdict is Verdict.HEALTHY:
        return []
    codes = {f.code for f in report.findings}
    q1 = report.finding("Q1")
    calls = {"dedupe": "D1" in codes, "quarantine": bool(codes & set(FILE_FINDINGS)),
             "rearm": q1 is not None and q1.verdict >= Verdict.STALLED}  # WARN is a failing run or two, not suspended
    return [a for a in ACTIONS if a in enabled and calls[a]]


def _run_fix(action: str, table, ref, engine, store, *, apply: bool, now, run_id, out, quarantine_kwargs=None):
    kw = dict(apply=apply, now=now, run_id=run_id, out=out)
    if action == "dedupe":
        from .fixes.dedupe import dedupe

        result = dedupe(table, ref, engine, store, **kw)
        plan = result.plan
        return (result.committed, len(plan.files) if plan else 0, plan.extra_rows if plan else 0,
                bool(plan) and (result.committed is not None or not apply))
    if action == "quarantine":
        from .fixes.quarantine import quarantine

        # Dry-run first to learn the row count this run would hide, then apply with exactly that bound.
        plan_out = io.StringIO()
        qkw = dict(quarantine_kwargs or {})
        planned = quarantine(table, ref, engine, store, apply=False, max_rows=None, now=now, run_id=run_id,
                             out=plan_out, **qkw)
        rows = planned.plan.rows if planned.plan else 0
        files = len(planned.plan.files) if planned.plan else 0
        if not apply:
            out.write(plan_out.getvalue())
            return None, files, rows, True
        result = quarantine(table, ref, engine, store, apply=True, max_rows=rows, now=now, run_id=run_id, out=out,
                            **qkw)
        return result.committed, files, rows, True
    from .fixes.rearm import rearm

    result = rearm(table, ref, engine, store, **kw)
    return None, 0, 0, result.applied or not apply


def run_auto(catalog, refs: Sequence[TableRef], engine, store, *, enabled: Sequence[str], apply: bool,
             now: datetime, run_id: str, setup: str = "", on_report: Optional[Callable] = None,
             out=None, clock: Callable[[], float] = time.monotonic, quarantine_kwargs: Optional[dict] = None):
    """Returns (reports, records, errors). `on_report` is called with each table's report as soon as it exists."""
    import sys

    out = out or sys.stdout
    reports: List[TableReport] = []
    records: List[ActionRecord] = []
    errors = 0
    for ref in refs:
        try:
            table = catalog.load_table(str(ref))
            report = check(table, ref, engine, deep=False, now=now, setup=setup, run_id=run_id)
        except Exception as e:  # one broken table must not hide the rest of the database
            print(f"error: {ref}: {type(e).__name__}: {e}", file=sys.stderr)
            errors += 1
            continue
        reports.append(report)
        if on_report:
            on_report(report)
        done: Dict[str, ActionRecord] = {}
        for action in wanted_actions(report, enabled):
            if action == "rearm" and done.get("quarantine", ActionRecord(ref, "", "")).outcome == APPLIED:
                continue  # quarantine already re-armed the optimizer
            started = clock()
            print(f"auto       {ref}: {action}{'' if apply else ' (dry run)'}", file=out)
            try:
                table = catalog.load_table(str(ref))  # fresh snapshot: the previous fix may have committed
                snapshot_id, files, rows, did = _run_fix(action, table, ref, engine, store, apply=apply, now=now,
                                                         run_id=run_id, out=out,
                                                         quarantine_kwargs=quarantine_kwargs)
                rec = ActionRecord(ref, action, (APPLIED if apply else DRY_RUN) if did else SKIPPED,
                                   "" if did else "nothing to do", files, rows, snapshot_id)
            except Refused as e:
                rec = ActionRecord(ref, action, REFUSED, e.rule)
            except InvariantFailed as e:
                rec = ActionRecord(ref, action, FAILED, f"InvariantFailed: {str(e)[:200]}")
                errors += 1
            except Exception as e:  # any other failure of one fix must not stop the other tables
                rec = ActionRecord(ref, action, FAILED, f"{type(e).__name__}: {str(e)[:200]}")
                errors += 1
            rec.seconds = clock() - started
            print(f"auto       {ref}: {action} -> {rec.outcome}" + (f" ({rec.reason})" if rec.reason else ""),
                  file=out)
            done[action] = rec
            records.append(rec)
    return reports, records, errors
