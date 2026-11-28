"""Shared by every fix: the commit-retry loop, snapshot properties, and the checks on what a commit did."""
from __future__ import annotations

import sys
import time
from typing import IO, Callable, Dict, List, Optional, Set, Tuple, TypeVar

from pyiceberg import exceptions as _exc

from .. import config
from ..walk import Walk

T = TypeVar("T")

# pyiceberg 0.10 raises CommitFailedException when another writer won. Newer releases retry by themselves and
# then raise ValidationException when the rebased commit conflicts. Both mean: rebuild the plan and try again.
LOST_RACE = tuple(getattr(_exc, name) for name in ("CommitFailedException", "ValidationException") if hasattr(_exc, name))


def snapshot_properties(run_id: str, action: str, files: int, rows: int) -> Dict[str, str]:
    return {config.PROP_RUN_ID: run_id, config.PROP_ACTION: action, config.PROP_FILES: str(files),
            config.PROP_ROWS: str(rows)}


def commit_with_retry(
    table,
    attempt: Callable[[object], T],
    *,
    retries: int = config.COMMIT_RETRIES,
    sleep: Callable[[float], None] = time.sleep,
    out: Optional[IO[str]] = None,
    deadline_seconds: float = config.FIX_COMMIT_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Tuple[T, int, object]:
    """Call attempt(table) until it commits. After a lost race, reload the table and let attempt rebuild.

    The table is reloaded before the first attempt too: on a busy table the plan's snapshot is already old.
    Returns (attempt's result, attempts made, the table as of the last attempt).
    """
    out = out or sys.stdout
    start = clock()
    table = table.refresh()
    attempts = 0
    while True:
        attempts += 1
        try:
            return attempt(table), attempts, table
        except LOST_RACE as e:
            if attempts > retries or clock() - start > deadline_seconds:
                raise
            wait = min(config.COMMIT_MAX_WAIT_SECONDS, 2 ** attempts)
            print(f"commit conflict ({type(e).__name__}): another writer committed first. "
                  f"Rebuilding the plan and retrying in {wait}s ({attempts}/{retries})", file=out, flush=True)
            sleep(wait)
            table = table.refresh()


def find_our_snapshot(table, run_id: str, action: str):
    for s in sorted(table.metadata.snapshots, key=lambda s: s.timestamp_ms, reverse=True):
        props = s.summary.additional_properties if s.summary else {}
        if props.get(config.PROP_RUN_ID) == run_id and props.get(config.PROP_ACTION) == action:
            return s
    return None


def _operation(snapshot) -> str:
    return snapshot.summary.operation.value if snapshot is not None and snapshot.summary else "unknown"


def others_rows(table, ours_id: int, base_id: int) -> Tuple[int, int, Set[str]]:
    """(snapshots, net rows, operations) other writers committed between the plan's snapshot and ours."""
    count = rows = 0
    ops: Set[str] = set()
    snap = table.snapshot_by_id(ours_id)
    parent = snap.parent_snapshot_id if snap else None
    while parent is not None and parent != base_id:
        s = table.snapshot_by_id(parent)
        if s is None:  # expired: we can't account for it
            ops.add("unknown")
            break
        props = s.summary.additional_properties if s.summary else {}
        rows += int(props.get("added-records", 0)) - int(props.get("deleted-records", 0))
        count += 1
        ops.add(_operation(s))
        parent = s.parent_snapshot_id
    return count, rows, ops


def only_appends_since(table, base_id: int) -> bool:
    """Every snapshot after base_id on the current branch is an append. Appends only add paths, so a plan
    built on base_id is still valid and the DataFiles it holds still match by path."""
    snap = table.current_snapshot()
    while snap is not None and snap.snapshot_id != base_id:
        if _operation(snap) != "append":
            return False
        snap = table.snapshot_by_id(snap.parent_snapshot_id) if snap.parent_snapshot_id is not None else None
    return snap is not None


def has_properties(snapshot, run_id: str, action: str) -> bool:
    props = snapshot.summary.additional_properties if snapshot is not None and snapshot.summary else {}
    return (props.get(config.PROP_RUN_ID) == run_id and props.get(config.PROP_ACTION) == action
            and config.PROP_FILES in props and config.PROP_ROWS in props)


def ref_counts(w: Walk, paths: Set[str]) -> Dict[str, int]:
    counts = dict.fromkeys(paths, 0)
    for r in w.refs:
        if r.file_path in counts:
            counts[r.file_path] += 1
    return counts


def report_failures(failed: List[str], out: IO[str]) -> None:
    for line in failed:
        print(f"invariant failed: {line}", file=out)


def listing_unchanged(before: Optional[dict], after: Optional[dict]) -> bool:
    return before is None or after is None or before == after
