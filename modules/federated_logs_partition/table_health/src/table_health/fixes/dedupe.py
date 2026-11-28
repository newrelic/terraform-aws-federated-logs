"""fix dedupe: keep one reference to each data file the manifests list more than once. Metadata only."""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import IO, Callable, Dict, List, Optional

from .. import config
from ..attribution import fix_gate
from ..checks import check
from ..checks.deep import basename, group_hours, hour_label
from ..model import InvariantFailed, Refused, TableRef, utc_text
from ..walk import LiveRef, Walk, walk
from .invariants import commit_with_retry, find_our_snapshot, has_properties, only_appends_since, others_rows, \
    ref_counts, report_failures, snapshot_properties


@dataclass
class DedupePlan:
    table: str
    snapshot_id: int
    files: Dict[str, List[LiveRef]]
    data_files: Dict[str, object]
    extra_refs: int
    extra_rows: int
    extra_ref_pct: float
    hours: List[str]

    def to_json(self) -> dict:
        return {"table": self.table, "action": "dedupe", "snapshotId": self.snapshot_id,
                "extraRefs": self.extra_refs, "extraRows": self.extra_rows, "extraRefPct": self.extra_ref_pct,
                "hours": self.hours,
                "files": [{"path": p, "references": len(refs), "rows": refs[0].record_count}
                          for p, refs in sorted(self.files.items())]}


@dataclass
class DedupeResult:
    plan: Optional[DedupePlan] = None
    committed: Optional[int] = None
    attempts: int = 0
    failed: List[str] = field(default_factory=list)


def build_plan(table, ref: TableRef, now: datetime) -> "tuple[Optional[DedupePlan], Walk]":
    w = walk(table)
    if not w.duplicates:
        return None, w
    extra_refs = sum(len(refs) - 1 for refs in w.duplicates.values())
    dup_walk = Walk(refs=[r for refs in w.duplicates.values() for r in refs])
    hours = sorted(hour_label(k) for k in group_hours(table, dup_walk, now).by_hour)
    plan = DedupePlan(
        table=str(ref), snapshot_id=w.snapshot_id, files=dict(w.duplicates),
        data_files={p: w.data_files[p] for p in w.duplicates},
        extra_refs=extra_refs,
        extra_rows=sum((len(refs) - 1) * refs[0].record_count for refs in w.duplicates.values()),
        extra_ref_pct=round(100 * extra_refs / len(w.refs), 1), hours=hours)
    return plan, w


def _print_plan(plan: DedupePlan, out: IO[str]) -> None:
    print(f"plan       remove {plan.extra_refs} extra references to {len(plan.files)} files "
          f"({plan.extra_rows:,} rows counted twice, {plan.extra_ref_pct}% of references), "
          f"snapshot {plan.snapshot_id}", file=out)
    print(f"hours      {', '.join(plan.hours)}", file=out)
    for path, refs in sorted(plan.files.items()):
        print(f"  {basename(path)}  {len(refs)} references  {refs[0].record_count:,} rows", file=out)
    print(f"Query results change: queries will stop counting {plan.extra_rows:,} rows twice.", file=out)


def _commit(table, plan: DedupePlan, run_id: str) -> None:
    props = snapshot_properties(run_id, "dedupe", len(plan.files), plan.extra_rows)
    with table.transaction() as tx:
        with tx.update_snapshot(snapshot_properties=props).overwrite() as ow:
            # DataFile equality is by path, so the delete drops every reference and the append adds one back.
            for df in plan.data_files.values():
                ow.delete_data_file(df)
                ow.append_data_file(df)


def dedupe_invariants(before: Walk, after: Walk, plan: DedupePlan, *, others: int, others_rows_: int,
                      snapshot, run_id: str) -> List[str]:
    failed = []
    counts = ref_counts(after, set(plan.files))
    wrong = {basename(p): n for p, n in counts.items() if n != 1}
    if wrong:
        failed.append(f"I1: planned files without exactly one live reference: {wrong}")
    missing = before.paths - after.paths
    if missing:
        failed.append(f"I2: {len(missing)} files live before are gone after")
    want = before.live_rows - plan.extra_rows + others_rows_
    if after.live_rows != want:
        failed.append(f"I3: live rows {after.live_rows:,}, expected {want:,}")
    if not others and after.paths - before.paths:
        failed.append(f"I4: {len(after.paths - before.paths)} data files appeared that were not live before")
    if not has_properties(snapshot, run_id, "dedupe"):
        failed.append("I5: our snapshot lacks the nr.table-health.* properties")
    return failed


def dedupe(
    table,
    ref: TableRef,
    engine,
    store,
    *,
    apply: bool,
    now: datetime,
    run_id: str,
    out: Optional[IO[str]] = None,
    before_commit: Optional[Callable[[], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    retries: int = config.COMMIT_RETRIES,
) -> DedupeResult:
    out = out or sys.stdout
    report = check(table, ref, engine, deep=True, now=now, run_id=run_id)
    result = DedupeResult()
    if report.finding("D1") is None:
        print("nothing to dedupe: no file is referenced more than once", file=out)
        return result
    gate = fix_gate(report.cause, report.findings)
    if not gate.dedupe:
        raise Refused(gate.dedupe_refusal)

    plan, before = build_plan(table, ref, now)
    result.plan = plan
    _print_plan(plan, out)
    store.write_json(f"plans/{ref}.dedupe.json", plan.to_json())
    if not apply:
        print("dry run: nothing changed. Re-run with --apply to commit.", file=out)
        return result

    state = {"plan": plan, "before": before, "hook": before_commit}

    def attempt(t):
        plan_snapshot = state["plan"].snapshot_id
        if t.current_snapshot().snapshot_id != plan_snapshot and not only_appends_since(t, plan_snapshot):
            state["plan"], state["before"] = build_plan(t, ref, now)
            if state["plan"] is None:
                return None
        if state["hook"] is not None:
            state.pop("hook")()
            state["hook"] = None
        _commit(t, state["plan"], run_id)
        return t

    committed, result.attempts, table = commit_with_retry(table, attempt, retries=retries, sleep=sleep, out=out)
    if committed is None:
        print("nothing to commit: another writer removed the duplicates first", file=out)
        return result
    plan, before = state["plan"], state["before"]
    result.plan = plan
    ours = find_our_snapshot(table, run_id, "dedupe")
    result.committed = ours.snapshot_id
    store.append_line("actions.log", f"{utc_text(now)} dedupe {ref} snapshot {ours.snapshot_id} "
                                     f"files={len(plan.files)} rows={plan.extra_rows}")
    others, rows, _ = others_rows(table, ours.snapshot_id, plan.snapshot_id)
    after = walk(table, snapshot_id=ours.snapshot_id)
    result.failed = dedupe_invariants(before, after, plan, others=others, others_rows_=rows, snapshot=ours,
                                      run_id=run_id)
    if result.failed:
        report_failures(result.failed, out)
        print("do not re-arm: send this output to New Relic support", file=out)
        raise InvariantFailed("; ".join(result.failed))
    print(f"verified   snapshot {ours.snapshot_id}: every planned file has one reference, "
          f"{after.live_rows:,} live rows (was {before.live_rows:,})", file=out)
    return result
