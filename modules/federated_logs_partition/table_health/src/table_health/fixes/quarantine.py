"""fix quarantine: copy unreadable files aside, record them, then remove their references. Rows become unreadable."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import IO, Callable, List, Optional, Tuple

from pyiceberg.table.snapshots import Operation
from pyiceberg.table.update.snapshot import _OverwriteFiles

from .. import config
from ..attribution import FILE_FINDINGS, fix_gate
from ..checks import check
from ..checks.deep import basename, group_hours, hour_label
from ..checks.quick import snapshot_infos
from ..model import InvariantFailed, Refused, TableRef, utc_text
from ..walk import Walk, walk
from .invariants import commit_with_retry, find_our_snapshot, only_appends_since, others_rows, report_failures, \
    snapshot_properties
from .rearm import optimizer_disabled

_CHUNK = 8 * 1024 * 1024


def _local(path: str) -> Optional[str]:
    if path.startswith("file://"):
        return path[len("file://"):]
    return None if "://" in path else path


def checksum(io, path: str) -> Tuple[int, str]:
    h, size = hashlib.sha256(), 0
    with io.new_input(path).open() as f:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def copy_object(io, src: str, dst: str) -> Tuple[int, str]:
    """Copy src to a new object dst (never overwriting) and return the source's size and sha256."""
    local = _local(dst)
    if local is not None:
        os.makedirs(os.path.dirname(local), exist_ok=True)
    h, size = hashlib.sha256(), 0
    with io.new_input(src).open() as fin, io.new_output(dst).create(overwrite=False) as fout:
        while True:
            chunk = fin.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
            fout.write(chunk)
            size += len(chunk)
    return size, h.hexdigest()


def write_object(io, path: str, data: bytes) -> None:
    local = _local(path)
    if local is not None:
        os.makedirs(os.path.dirname(local), exist_ok=True)
    with io.new_output(path).create(overwrite=True) as f:
        f.write(data)


def default_corrupted_root(table_location: str) -> str:
    """corrupted/ at the root of the table's bucket (where the lifecycle rule expires it), or beside a local table."""
    scheme, sep, rest = table_location.partition("://")
    if sep and scheme != "file":
        return f"{scheme}://{rest.split('/', 1)[0]}/corrupted"
    path = rest if sep else table_location
    return "file://" + os.path.dirname(path.rstrip("/")) + "/corrupted"


@dataclass
class PlannedFile:
    path: str
    reason: str
    rows: int
    hour: str
    convertible: Optional[bool]
    partition: list
    spec_id: int
    manifest_size: int
    evidence: dict


@dataclass
class QuarantinePlan:
    table: str
    snapshot_id: int
    files: List[PlannedFile]
    live_rows: int
    earlier_rows_24h: int
    data_files: dict = field(default_factory=dict, repr=False)  # path -> DataFile from the plan's walk

    @property
    def rows(self) -> int:
        return sum(f.rows for f in self.files)

    @property
    def share_pct(self) -> float:
        return 100 * (self.earlier_rows_24h + self.rows) / self.live_rows if self.live_rows else 100.0

    def to_json(self) -> dict:
        return {"table": self.table, "action": "quarantine", "snapshotId": self.snapshot_id, "rows": self.rows,
                "liveRows": self.live_rows, "earlierRows24h": self.earlier_rows_24h,
                "files": [{"path": f.path, "reason": f.reason, "rows": f.rows, "hour": f.hour,
                           "convertible": f.convertible} for f in self.files]}


@dataclass
class QuarantineResult:
    plan: Optional[QuarantinePlan] = None
    committed: Optional[int] = None
    audit_path: Optional[str] = None
    failed: List[str] = field(default_factory=list)


def _earlier_rows(table, now: datetime) -> int:
    since = now - timedelta(hours=24)
    return sum(int(s.summary.get(config.PROP_ROWS, "0") or 0) for s in snapshot_infos(table)
               if s.timestamp >= since and s.summary.get(config.PROP_ACTION) == "quarantine")


def build_plan(table, ref: TableRef, report, files: List[str], now: datetime) -> Tuple[QuarantinePlan, Walk]:
    w = walk(table, keep=set(files))
    refs = {r.file_path: r for r in w.refs if r.file_path in set(files)}
    hours = {}
    for key, rs in group_hours(table, Walk(refs=list(refs.values())), now).by_hour.items():
        for r in rs:
            hours[r.file_path] = hour_label(key)
    planned = []
    for f in (x for x in report.findings if x.code in FILE_FINDINGS):
        for entry in f.detail.get("files", []):
            path = entry["path"]
            if path not in refs or any(p.path == path for p in planned):
                continue
            r = refs[path]
            planned.append(PlannedFile(
                path=path, reason=f.code, rows=r.record_count, hour=hours.get(path, "untimed"),
                convertible=entry.get("convertible"), partition=list(r.partition), spec_id=r.spec_id,
                manifest_size=r.file_size_in_bytes,
                evidence={"summary": f.summary, **{k: v for k, v in entry.items() if k not in ("path", "rows")}}))
    plan = QuarantinePlan(table=str(ref), snapshot_id=w.snapshot_id, files=planned, live_rows=w.live_rows,
                          earlier_rows_24h=_earlier_rows(table, now),
                          data_files={p.path: w.data_files[p.path] for p in planned})
    return plan, w


def _print_plan(plan: QuarantinePlan, out: IO[str]) -> None:
    print(f"plan       quarantine {len(plan.files)} files, {plan.rows:,} rows "
          f"({100 * plan.rows / plan.live_rows if plan.live_rows else 0:.2f}% of live rows; "
          f"{plan.share_pct:.2f}% with the last 24 hours), snapshot {plan.snapshot_id}", file=out)
    for f in plan.files:
        mark = "  repairable by rewrite later" if f.convertible else ""
        print(f"  {f.reason}  {f.hour}  {f.rows:,} rows  {f.path}{mark}", file=out)
    print("Queries will stop returning these rows. A copy of each file is kept under corrupted/ "
          "and `table-health fix restore` adds it back.", file=out)


def _commit(table, plan: QuarantinePlan, props: dict) -> None:
    files = [f.path for f in plan.files]
    data_files = plan.data_files
    if not only_appends_since(table, plan.snapshot_id):  # something rewrote the table: find the files again
        data_files = walk(table, keep=set(files)).data_files
        missing = [p for p in files if p not in data_files]
        if missing:
            raise InvariantFailed(f"planned files are no longer live: {', '.join(basename(p) for p in missing)}")
    with table.transaction() as tx:
        # A file-level delete snapshot: the public API deletes only by row filter.
        with _OverwriteFiles(operation=Operation.DELETE, transaction=tx, io=table.io,
                             snapshot_properties=props) as op:
            for p in files:
                op.delete_data_file(data_files[p])


def quarantine_invariants(before: Walk, after: Walk, paths: List[str], *, plan_rows: int, audited_rows: int,
                          others_rows: int, others_ops: set, within_limits: bool) -> List[str]:
    failed = []
    if after.live_rows != before.live_rows - plan_rows + others_rows or audited_rows != plan_rows:
        failed.append(f"X2: live rows {after.live_rows:,}, expected {before.live_rows - plan_rows + others_rows:,} "
                      f"(audit says {audited_rows:,} rows quarantined)")
    # Appends only add paths, so the set of paths that left the table is checkable unless something else ran.
    if others_ops <= {"append"} and before.paths - after.paths != set(paths):
        failed.append("X2: the files that left the table are not exactly the planned ones")
    if not within_limits:
        failed.append("X3: the run went past a limit")
    return failed


def quarantine(
    table,
    ref: TableRef,
    engine,
    store,
    *,
    apply: bool,
    max_rows: Optional[int],
    now: datetime,
    run_id: str,
    corrupted_root: Optional[str] = None,
    out: Optional[IO[str]] = None,
    max_files: int = config.QUARANTINE_MAX_FILES,
    max_row_pct: float = config.QUARANTINE_MAX_ROW_PCT_24H,
    crash_after_copy: bool = False,
    before_commit: Optional[Callable[[], None]] = None,
    sleep: Callable[[float], None] = time.sleep,
    retries: int = config.COMMIT_RETRIES,
) -> QuarantineResult:
    out = out or sys.stdout
    report = check(table, ref, engine, deep=True, now=now, run_id=run_id)
    gate = fix_gate(report.cause, report.findings)
    if not gate.quarantine_files:
        raise Refused(gate.quarantine_refusal)
    state = engine.get_state(ref)
    if state is not None and any(r.status == "in_progress" for r in state.runs):
        raise Refused("a compaction run is in progress")

    plan, before = build_plan(table, ref, report, gate.quarantine_files, now)
    result = QuarantineResult(plan=plan)
    _print_plan(plan, out)
    if len(plan.files) > max_files:
        raise Refused(f"the plan has {len(plan.files)} files (limit {max_files} per run)")
    if plan.share_pct > max_row_pct:
        raise Refused(f"quarantined rows in 24 hours would be {plan.share_pct:.2f}% of live rows "
                      f"(limit {max_row_pct:g}%)")
    store.write_json(f"plans/{ref}.quarantine.json", plan.to_json())
    if not apply:
        print(f"dry run: nothing changed. To apply: table-health fix quarantine {ref} --apply --max-rows {plan.rows}",
              file=out)
        return result
    if max_rows is None or max_rows < plan.rows:
        raise Refused(f"--max-rows {max_rows} is smaller than the {plan.rows} rows this plan hides")

    io = table.io
    dest = f"{(corrupted_root or default_corrupted_root(table.location())).rstrip('/')}/{ref.table}/{run_id}"
    audit_path = f"{dest}/audit.json"
    paths = [f.path for f in plan.files]
    props = snapshot_properties(run_id, "quarantine", len(paths), plan.rows)
    with optimizer_disabled(engine, ref, state, store, out):
        audit = {"runId": run_id, "table": str(ref), "snapshotIdBefore": plan.snapshot_id, "snapshotIdAfter": None,
                 "appliedAt": utc_text(now), "files": []}
        for f in plan.files:
            copy_path = f"{dest}/{basename(f.path)}"
            size, digest = copy_object(io, f.path, copy_path)
            if checksum(io, copy_path) != (size, digest):
                raise InvariantFailed(f"X1: the copy of {basename(f.path)} differs from the original")
            audit["files"].append({"path": f.path, "copyPath": copy_path, "size": size, "checksum": digest,
                                   "rows": f.rows, "hour": f.hour, "reason": f.reason, "evidence": f.evidence,
                                   "partition": f.partition, "specId": f.spec_id, "manifestSize": f.manifest_size})
        # The record must exist before the commit, so a crash can't leave a hidden file with no record.
        write_object(io, audit_path, json.dumps(audit, indent=2).encode())
        result.audit_path = audit_path
        if crash_after_copy:
            raise RuntimeError("simulated crash between the copy and the commit")
        hooks = [before_commit] if before_commit else []

        def attempt(t):
            if hooks:
                hooks.pop()()
            _commit(t, plan, props)
            return t

        _, _, table = commit_with_retry(table, attempt, retries=retries, sleep=sleep, out=out)
        ours = find_our_snapshot(table, run_id, "quarantine")
        result.committed = ours.snapshot_id
        audit["snapshotIdAfter"] = ours.snapshot_id
        write_object(io, audit_path, json.dumps(audit, indent=2).encode())
    store.append_line("actions.log", f"{utc_text(now)} quarantine {ref} snapshot {ours.snapshot_id} "
                                     f"files={len(paths)} rows={plan.rows} audit={audit_path}")

    _, rows, ops = others_rows(table, ours.snapshot_id, plan.snapshot_id)
    after = walk(table, snapshot_id=ours.snapshot_id)
    failed = quarantine_invariants(
        before, after, paths, plan_rows=plan.rows, audited_rows=sum(e["rows"] for e in audit["files"]),
        others_rows=rows, others_ops=ops, within_limits=len(paths) <= max_files and plan.share_pct <= max_row_pct)
    result.failed = failed
    if failed:
        report_failures(failed, out)
        raise InvariantFailed("; ".join(failed))
    print(f"quarantined {len(paths)} files ({plan.rows:,} rows) in snapshot {ours.snapshot_id}; "
          f"audit record {audit_path}", file=out)
    return result
