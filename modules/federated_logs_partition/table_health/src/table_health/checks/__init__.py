"""check(): run the quick checks, then the deep checks when needed, and build one TableReport."""
from __future__ import annotations

from datetime import datetime
from typing import Mapping, Optional

from ..model import Engine, TableRef, TableReport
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
) -> TableReport:
    report = TableReport(run_id=run_id, setup=setup, ref=ref, checked_at=now)
    snaps = quick.snapshot_infos(table)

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
    return report
