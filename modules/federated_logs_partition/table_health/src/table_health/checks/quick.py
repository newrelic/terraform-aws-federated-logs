"""Quick checks: they read table metadata and the manifest list, never the manifests themselves."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from pyiceberg.conversions import from_bytes
from pyiceberg.manifest import ManifestContent
from pyiceberg.schema import Schema
from pyiceberg.types import IcebergType, ListType, MapType, StructType

from .. import config
from ..model import Certainty, Finding, OptimizerState, Verdict

PAGE_VERSION_PROPERTY = "write.parquet.page-version"


@dataclass(frozen=True)
class SnapshotInfo:
    snapshot_id: int
    timestamp: datetime
    operation: str
    summary: Dict[str, str]


def snapshot_infos(table) -> List[SnapshotInfo]:
    """Snapshots in the retained history, newest first."""
    out = []
    for s in table.metadata.snapshots:
        op = s.summary.operation.value if s.summary is not None else "unknown"
        props = dict(s.summary.additional_properties) if s.summary is not None else {}
        out.append(SnapshotInfo(s.snapshot_id, datetime.fromtimestamp(s.timestamp_ms / 1000, timezone.utc), op, props))
    out.sort(key=lambda s: s.timestamp, reverse=True)
    return out


def _hours(delta) -> float:
    return delta.total_seconds() / 3600


def _newest(snaps: Sequence[SnapshotInfo], operation: str) -> Optional[SnapshotInfo]:
    return next((s for s in snaps if s.operation == operation), None)


def hours_since_replace(snaps: Sequence[SnapshotInfo], now: datetime) -> Optional[int]:
    last = _newest(snaps, "replace")
    return int(_hours(now - last.timestamp)) if last else None


def q2_progress(
    snaps: Sequence[SnapshotInfo],
    now: datetime,
    *,
    append_window_hours: float = config.Q2_APPEND_WINDOW_HOURS,
    replace_window_hours: float = config.Q2_REPLACE_WINDOW_HOURS,
) -> Tuple[Optional[Finding], str]:
    """Q2: appends keep arriving and no replace snapshot has landed. Returns (finding, note)."""
    if not snaps:
        return None, ""
    last_append = _newest(snaps, "append")
    last_replace = _newest(snaps, "replace")
    history_hours = _hours(now - snaps[-1].timestamp)
    if last_append is None or _hours(now - last_append.timestamp) > append_window_hours:
        return None, ""
    if last_replace is not None and _hours(now - last_replace.timestamp) <= replace_window_hours:
        return None, ""
    append_minutes = int((now - last_append.timestamp).total_seconds() // 60)
    if last_replace is None:
        if history_hours < replace_window_hours:
            return None, "insufficient history"
        summary = (f"Appends are arriving (the last {append_minutes} min ago) and there is no replace "
                   f"in retained history ({int(history_hours)} hours).")
    else:
        summary = (f"No replace snapshot in the last {int(_hours(now - last_replace.timestamp))} h; "
                   f"the last append was {append_minutes} min ago.")
    detail = {"lastAppendAt": last_append.timestamp.isoformat(),
              "lastReplaceAt": last_replace.timestamp.isoformat() if last_replace else None,
              "historyHours": round(history_hours, 1)}
    return Finding("Q2", Verdict.STALLED, summary, Certainty.NONE, detail=detail), ""


def q3_size(
    table,
    *,
    now: datetime,
    metadata_json_bytes: Optional[int] = config.Q3_METADATA_JSON_BYTES,
    manifest_count: Optional[int] = config.Q3_MANIFEST_COUNT,
    manifest_total_bytes: Optional[int] = config.Q3_MANIFEST_TOTAL_BYTES,
    snapshot_count: Optional[int] = config.Q3_SNAPSHOT_COUNT,
) -> Tuple[Optional[Finding], dict]:
    """Q3: metadata and manifest size. Always returns the sizes; WARN only past a threshold that is set."""
    meta = table.metadata
    snapshots = meta.snapshots
    current = table.current_snapshot()
    manifests = [m for m in current.manifests(table.io)] if current else []
    data_manifests = [m for m in manifests if m.content == ManifestContent.DATA]
    lengths = [m.manifest_length for m in data_manifests]
    oldest = min((s.timestamp_ms for s in snapshots), default=None)
    sizes = {
        "metadataBytes": len(table.io.new_input(table.metadata_location)),
        "metadataLogLength": len(meta.metadata_log),
        "snapshotCount": len(snapshots),
        "oldestSnapshotAgeHours": (round(_hours(now - datetime.fromtimestamp(oldest / 1000, timezone.utc)), 1)
                                   if oldest is not None else None),
        "manifestCount": len(data_manifests),
        "manifestBytes": sum(lengths),
        "manifestAvgBytes": (sum(lengths) // len(lengths)) if lengths else 0,
        "manifestLargestBytes": max(lengths, default=0),
    }
    limits = [("metadataBytes", metadata_json_bytes, "metadata.json is {v:,} bytes (limit {t:,})"),
              ("manifestCount", manifest_count, "{v:,} manifests (limit {t:,})"),
              ("manifestBytes", manifest_total_bytes, "{v:,} bytes of manifests (limit {t:,})"),
              ("snapshotCount", snapshot_count, "{v:,} snapshots (limit {t:,})")]
    over = [(key, text.format(v=sizes[key], t=limit)) for key, limit, text in limits
            if limit is not None and sizes[key] > limit]
    if not over:
        return None, sizes
    summary = "Table metadata is large: " + "; ".join(text for _, text in over) + "."
    detail = dict(sizes, over=[key for key, _ in over])
    return Finding("Q3", Verdict.WARN, summary, Certainty.NONE, detail=detail), sizes


def consecutive_failures(state: OptimizerState) -> int:
    """Failed runs in a row from the newest, skipping runs still in progress."""
    n = 0
    for r in state.runs:
        if r.status == "in_progress":
            continue
        if r.status != "failed":
            break
        n += 1
    return n


def q1_optimizer(
    state: Optional[OptimizerState],
    now: datetime,
    *,
    has_old_data: bool,
    warn_failures: int = config.Q1_WARN_FAILURES,
    block_failures: int = config.Q1_BLOCK_FAILURES,
    stall_hours: float = config.Q1_STALL_HOURS,
) -> Optional[Finding]:
    """Q1: the managed compactor's own state and run history (evidence A)."""
    if state is None:
        return Finding("Q1", Verdict.WARN, "The table has no compaction optimizer.", Certainty.NONE,
                       detail={"consecutiveFailures": 0, "lastRunAt": None, "suspected": False})
    failures = consecutive_failures(state)
    last = state.runs[0] if state.runs else None
    suspected = bool(state.enabled and last is not None and last.status == "failed"
                     and _hours(now - max(r.started_at for r in state.runs)) > stall_hours)
    detail = {"consecutiveFailures": failures, "lastRunAt": last.started_at.isoformat() if last else None,
              "suspected": suspected}
    if not state.enabled:
        return Finding("Q1", Verdict.WARN, "The compaction optimizer is disabled.", Certainty.NONE, detail=detail)
    if last is None:
        if not has_old_data:
            return None
        return Finding("Q1", Verdict.WARN, f"The compaction optimizer has never run, and the table holds data "
                       f"older than {config.SETTLE_WINDOW_HOURS} hours.", Certainty.NONE, detail=detail)
    verdict = Verdict.HEALTHY
    parts = []
    if failures >= block_failures:
        verdict = Verdict.BLOCKED
    elif failures >= warn_failures:
        verdict = Verdict.WARN
    if failures:
        parts.append(f"the last {failures} runs failed")
    if suspected:
        verdict = max(verdict, Verdict.STALLED)
        parts.append(f"no run has started for {int(_hours(now - last.started_at))} h (suspected suspension)")
    if verdict is Verdict.HEALTHY:
        return None
    return Finding("Q1", verdict, "Optimizer enabled; " + ", ".join(parts) + ".", Certainty.NONE, detail=detail)


def oldest_partition_hour(table) -> Optional[float]:
    """The oldest hour (hours since the epoch) any live data manifest covers, from the manifest list only."""
    current = table.current_snapshot()
    if current is None:
        return None
    specs, schema = table.specs(), table.schema()
    oldest = None
    for m in current.manifests(table.io):
        if m.content != ManifestContent.DATA or not m.partitions:
            continue
        spec = specs.get(m.partition_spec_id)
        if spec is None:
            continue
        ptype = spec.partition_type(schema)
        for i, pf in enumerate(spec.fields):
            span = {"hour": 1, "day": 24}.get(str(pf.transform))
            summary = m.partitions[i] if i < len(m.partitions) else None
            if not span or summary is None or summary.lower_bound is None:
                continue
            hour = from_bytes(ptype.fields[i].field_type, summary.lower_bound) * span
            oldest = hour if oldest is None else min(oldest, hour)
            break
    return oldest


def has_data_older_than(table, now: datetime, hours: float = config.SETTLE_WINDOW_HOURS) -> bool:
    oldest = oldest_partition_hour(table)
    if oldest is not None:
        return now.timestamp() / 3600 - oldest > hours
    snaps = table.metadata.snapshots
    return bool(snaps) and now.timestamp() * 1000 - min(s.timestamp_ms for s in snaps) > hours * 3_600_000


def q4_properties(table) -> Optional[Finding]:
    """Q4: the property behind the RLE boolean failure. Only Glue's reader fails on it, so it is suspected."""
    value = table.properties.get(PAGE_VERSION_PROPERTY)
    if value is None:
        return None
    return Finding("Q4", Verdict.WARN, f"Table property {PAGE_VERSION_PROPERTY}={value} is set.",
                   Certainty.SUSPECTED, detail={"property": PAGE_VERSION_PROPERTY, "value": value})


def _paths(prefix: str, field_type: IcebergType, out: List[str]) -> None:
    if isinstance(field_type, StructType):
        children = [(f.name, f.field_type) for f in field_type.fields]
    elif isinstance(field_type, ListType):
        children = [("element", field_type.element_type)]
    elif isinstance(field_type, MapType):
        children = [("key", field_type.key_type), ("value", field_type.value_type)]
    else:
        return
    for name, child in children:
        path = f"{prefix}.{name}" if prefix else name
        out.append(path)
        _paths(path, child, out)


def flatten_field_paths(schema: Schema) -> List[str]:
    out: List[str] = []
    _paths("", schema.as_struct(), out)
    return out


def q5_case_collisions(schema: Schema) -> Optional[Finding]:
    """Q5: two field paths that differ only by case (Glue fails with "Multiple entries with same key")."""
    groups: Dict[str, List[str]] = defaultdict(list)
    for path in flatten_field_paths(schema):
        groups[path.lower()].append(path)
    collisions = [sorted(paths) for paths in groups.values() if len(paths) > 1]
    if not collisions:
        return None
    collisions.sort()
    shown = ", ".join(" and ".join(c) for c in collisions)
    return Finding("Q5", Verdict.BLOCKED, f"Column names differ only by case: {shown}.", Certainty.CERTAIN,
                   detail={"collisions": collisions})
