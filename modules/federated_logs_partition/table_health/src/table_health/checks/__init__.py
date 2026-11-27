"""check(): run the quick checks, then the deep checks when needed, and build one TableReport."""
from __future__ import annotations

from datetime import datetime
from typing import List, Mapping, Optional

from .. import config
from ..model import Cause, Engine, TableRef, TableReport, Verdict
from ..walk import walk
from . import deep as deep_checks
from . import quick

_THRESHOLD_NAMES = ("metadata_json_bytes", "manifest_count", "manifest_total_bytes", "snapshot_count")


def check(
    table,
    ref: TableRef,
    engine: Optional[Engine],
    *,
    deep: bool,
    now: datetime,
    setup: str = "",
    run_id: str = "",
    thresholds: Optional[Mapping[str, Optional[int]]] = None,
    max_footer_reads: int = config.MAX_FOOTER_READS,
) -> TableReport:
    report = TableReport(run_id=run_id, setup=setup, ref=ref, checked_at=now)
    snaps = quick.snapshot_infos(table)

    if engine is not None:
        state = engine.get_state(ref)
        report.optimizer = state
        old = state is not None and state.enabled and not state.runs and quick.has_data_older_than(table, now)
        q1 = quick.q1_optimizer(state, now, has_old_data=old)
        if q1 is not None:
            report.findings.append(q1)
        if state is not None:
            report.failed_runs = [r for r in state.runs if r.status == "failed"]
            report.numbers["consecutiveFailures"] = quick.consecutive_failures(state)

    q2, note = quick.q2_progress(snaps, now)
    if note:
        report.notes.append(f"Q2: {note}")
    q3, sizes = quick.q3_size(table, now=now, **{k: v for k, v in (thresholds or {}).items() if k in _THRESHOLD_NAMES})
    for finding in (q2, q3, quick.q4_properties(table), quick.q5_case_collisions(table.schema())):
        if finding is not None:
            report.findings.append(finding)

    report.sizes = sizes
    report.numbers.update(
        hoursSinceReplace=quick.hours_since_replace(snaps, now),
        manifestCount=sizes["manifestCount"],
        manifestBytes=sizes["manifestBytes"],
        metadataBytes=sizes["metadataBytes"],
        snapshotCount=sizes["snapshotCount"],
    )

    if deep or report.findings:
        _deep(table, report, now, all_settled=bool(report.failed_runs) or q2 is not None,
              max_footer_reads=max_footer_reads)
    report.next_steps = next_steps(report)
    return report


def _deep(table, report: TableReport, now: datetime, *, all_settled: bool, max_footer_reads: int) -> None:
    w = walk(table)
    d1 = deep_checks.d1_duplicates(w)
    hours = deep_checks.group_hours(table, w, now)
    d2, flagged, buckets = deep_checks.d2_settled(hours)
    candidates = deep_checks.footer_candidates(hours, flagged, all_settled=all_settled)
    file_findings, coverage = deep_checks.footer_checks(table, candidates, max_reads=max_footer_reads)
    report.findings += [f for f in (d1, d2) if f is not None] + file_findings
    report.numbers["extraRefs"] = d1.detail["extraRefs"] if d1 else 0
    report.deep = dict(coverage, liveReferences=len(w.refs), untimedReferences=hours.untimed, sizeBuckets=buckets)


def next_steps(report: TableReport) -> List[str]:
    """The spec's finding-to-next-step table, in its order."""
    table = str(report.ref)
    steps: List[str] = []
    codes = {f.code for f in report.findings}

    d1 = report.finding("D1")
    if d1 is not None:
        if d1.detail.get("consistent") and d1.detail.get("extraRefPct", 100) <= config.DEDUPE_MAX_EXTRA_PCT:
            steps.append(f"table-health fix dedupe {table} --apply\n"
                         f"Query results will stop counting {d1.rows:,} rows twice. Tell the customer first.")
        else:
            steps.append("Do not fix. Send this report to New Relic support.")

    q1 = report.finding("Q1")
    other_blockers = [f for f in report.findings if f.verdict is Verdict.BLOCKED and f.code != "Q1"]
    if q1 is not None and q1.detail.get("suspected") and not other_blockers:
        steps.append(f"table-health fix rearm {table} --apply")

    file_findings = [f for f in report.findings if f.code in ("F1", "F2", "F3")]
    if file_findings and report.cause in (Cause.FILE, Cause.BOTH):
        rows = sum(f.rows for f in file_findings)
        lines = [f"table-health fix quarantine {table} --apply --max-rows {rows}",
                 f"Hides {rows:,} rows in these files; a copy of each is kept under corrupted/."]
        for f in file_findings:
            for entry in f.detail.get("files", []):
                mark = " (repairable by rewrite later)" if entry.get("convertible") else ""
                lines.append(f"  {f.code} {entry['path']} ({entry['rows']:,} rows){mark}")
        steps.append("\n".join(lines))

    if report.cause is Cause.INFRA:
        steps.append("Compaction failed for a reason outside the files. Check the optimizer role and its S3 and "
                     "Glue permissions, S3 or Glue throttling, the compaction job's capacity, and the Q3 sizes.")
    if report.cause is Cause.UNEXPLAINED:
        steps.append("Our checks did not find the cause. Send this report to New Relic support.")

    q3 = report.finding("Q3")
    if q3 is not None:
        over = set(q3.detail.get("over", []))
        if over & {"manifestBytes", "manifestCount"}:
            steps.append("Large manifests: run rewrite_manifests on the table "
                         "(Spark: CALL <catalog>.system.rewrite_manifests('<database>.<table>')).")
        if over & {"snapshotCount", "metadataBytes"}:
            steps.append("Too many snapshots or a large metadata.json: check the snapshot-expiry setting "
                         "(history.expire.max-snapshot-age-ms) and that the retention optimizer runs.")
    q4 = report.finding("Q4")
    if q4 is not None:
        steps.append(f"Table property {q4.detail['property']}={q4.detail['value']} is set: "
                     f"unset {q4.detail['property']}.")
    q5 = report.finding("Q5")
    if q5 is not None:
        pairs = "; ".join(" and ".join(c) for c in q5.detail["collisions"])
        steps.append(f"Rename or drop one column of each pair that differs only by case: {pairs}.")

    if codes == {"D2"}:
        steps.append("Compaction has not caught up. Check again after the next run.")
    return steps
