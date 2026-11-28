"""Deep checks: D1 and D2 from the manifest walk, F1 to F3 from Parquet footers."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .. import config
from ..model import Certainty, Finding, Verdict
from ..walk import LiveRef, Walk

HourKey = Tuple[int, int]  # (start, in hours since the epoch; span in hours: 1 for hour partitions, 24 for day)

_MIB = 1024 * 1024
BUCKETS = (("<1MB", 1 * _MIB), ("1-10MB", 10 * _MIB), ("10-20MB", 20 * _MIB), ("20-32MB", 32 * _MIB), (">=32MB", None))


def basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def is_writer_file(path: str, prefix: str = config.WRITER_PREFIX) -> bool:
    return basename(path).startswith(prefix)


# --- D1 --------------------------------------------------------------------------------------


def consistent(refs: List[LiveRef]) -> bool:
    return len({(r.record_count, r.file_size_in_bytes, r.partition, r.spec_id) for r in refs}) == 1


def d1_duplicates(w: Walk) -> Optional[Finding]:
    if not w.duplicates:
        return None
    extra_refs = sum(len(refs) - 1 for refs in w.duplicates.values())
    extra_rows = sum((len(refs) - 1) * refs[0].record_count for refs in w.duplicates.values())
    pct = round(100 * extra_refs / len(w.refs), 1)
    all_consistent = all(consistent(refs) for refs in w.duplicates.values())
    summary = f"{len(w.duplicates)} files are referenced more than once ({pct}% of references)."
    if not all_consistent:
        summary += " Some references disagree on row count, size or partition."
    return Finding("D1", Verdict.BLOCKED, summary, Certainty.CERTAIN, files=sorted(w.duplicates), rows=extra_rows,
                   detail={"consistent": all_consistent, "extraRefs": extra_refs, "extraRefPct": pct,
                           "extraRows": extra_rows})


# --- D2 --------------------------------------------------------------------------------------


@dataclass
class Hours:
    by_hour: Dict[HourKey, List[LiveRef]] = field(default_factory=dict)
    settled: Set[HourKey] = field(default_factory=set)
    untimed: int = 0  # references whose spec has no hour or day field


def _time_field(table, spec_id: int) -> Optional[Tuple[int, int]]:
    spec = table.specs().get(spec_id)
    for i, pf in enumerate(spec.fields if spec else []):
        span = {"hour": 1, "day": 24}.get(str(pf.transform))
        if span:
            return i, span
    return None


def group_hours(table, w: Walk, now: datetime, *, settle_hours: int = config.SETTLE_WINDOW_HOURS) -> Hours:
    hours = Hours()
    fields: Dict[int, Optional[Tuple[int, int]]] = {}
    cutoff = now.timestamp() / 3600 - settle_hours
    by_hour: Dict[HourKey, List[LiveRef]] = defaultdict(list)
    for ref in w.refs:
        if ref.spec_id not in fields:
            fields[ref.spec_id] = _time_field(table, ref.spec_id)
        tf = fields[ref.spec_id]
        value = ref.partition[tf[0]] if tf else None
        if value is None:
            hours.untimed += 1
            continue
        key = (value * tf[1], tf[1])
        by_hour[key].append(ref)
        if key[0] + key[1] < cutoff:
            hours.settled.add(key)
    hours.by_hour = dict(by_hour)
    return hours


def hour_label(key: HourKey) -> str:
    start = datetime.fromtimestamp(key[0] * 3600, timezone.utc)
    return start.strftime("%Y-%m-%dT%H:00Z") if key[1] == 1 else start.strftime("%Y-%m-%d")


def _bucket(size: int) -> str:
    for name, limit in BUCKETS:
        if limit is None or size < limit:
            return name
    return BUCKETS[-1][0]


def d2_settled(
    hours: Hours,
    *,
    small_bytes: int = config.SMALL_FILE_BYTES,
    min_small: int = config.D2_MIN_SMALL_FILES,
) -> Tuple[Optional[Finding], List[HourKey], Dict[str, Dict[str, int]]]:
    """Returns (finding, flagged hours oldest first, size buckets for every hour)."""
    buckets: Dict[str, Dict[str, int]] = {}
    small: Dict[HourKey, int] = {}
    for key in sorted(hours.by_hour):
        distinct = {r.file_path: r for r in hours.by_hour[key]}.values()
        counts = dict.fromkeys((name for name, _ in BUCKETS), 0)
        for r in distinct:
            counts[_bucket(r.file_size_in_bytes)] += 1
        buckets[hour_label(key)] = counts
        if key in hours.settled:
            small[key] = sum(1 for r in distinct if is_writer_file(r.file_path) and r.file_size_in_bytes < small_bytes)
    flagged = [key for key in sorted(small) if small[key] >= min_small]
    if not flagged:
        return None, [], buckets
    total = sum(small[k] for k in flagged)
    summary = (f"{len(flagged)} settled hours hold {total} {config.WRITER_PREFIX} files under "
               f"{small_bytes / _MIB:g} MB.")
    detail = {"smallFilesByHour": {hour_label(k): small[k] for k in flagged}}
    return Finding("D2", Verdict.STALLED, summary, Certainty.NONE, detail=detail), flagged, buckets


# --- F1 to F3 --------------------------------------------------------------------------------


def footer_candidates(hours: Hours, flagged: List[HourKey], *, all_settled: bool) -> List[LiveRef]:
    """Writer files in the flagged hours, or in every settled hour, oldest hour first, one per path."""
    keys = sorted(hours.settled) if all_settled else sorted(flagged)
    seen: Set[str] = set()
    out = []
    for key in keys:
        for r in hours.by_hour.get(key, []):
            if is_writer_file(r.file_path) and r.file_path not in seen:
                seen.add(r.file_path)
                out.append(r)
    return out


_STRINGISH = {"STRING", "NONE", "JSON", "ENUM"}
_INTISH = {"NONE", "INT"}


def check_type(itype: str, phys: str, logical: str) -> str:
    """'ok', 'promotion' or 'mismatch' for a Parquet column read as Iceberg type `itype`."""
    if itype == "boolean":
        return "ok" if phys == "BOOLEAN" else "mismatch"
    if itype == "int":
        return "ok" if phys == "INT32" and logical in _INTISH else "mismatch"
    if itype == "long":
        if phys == "INT64" and logical in _INTISH:
            return "ok"
        return "promotion" if phys == "INT32" and logical in _INTISH else "mismatch"
    if itype == "float":
        return "ok" if phys == "FLOAT" else "mismatch"
    if itype == "double":
        return "ok" if phys == "DOUBLE" else "promotion" if phys == "FLOAT" else "mismatch"
    if itype == "string":
        return "ok" if phys == "BYTE_ARRAY" and logical in _STRINGISH else "mismatch"
    if itype == "binary":
        return "ok" if phys in ("BYTE_ARRAY", "FIXED_LEN_BYTE_ARRAY") else "mismatch"
    if itype.startswith("timestamp"):
        return "ok" if (phys == "INT64" and logical == "TIMESTAMP") or phys == "INT96" else "mismatch"
    if itype == "date":
        return "ok" if phys == "INT32" and logical == "DATE" else "mismatch"
    if itype == "time":
        return "ok" if phys == "INT64" and logical == "TIME" else "mismatch"
    if itype.startswith("decimal"):
        return "ok" if logical == "DECIMAL" else "mismatch"
    if itype == "uuid" or itype.startswith("fixed"):
        return "ok" if phys == "FIXED_LEN_BYTE_ARRAY" else "mismatch"
    return "ok"  # nested and unknown types are not checked


_ARROW_TYPES = {
    "boolean": pa.bool_(), "int": pa.int32(), "long": pa.int64(), "float": pa.float32(), "double": pa.float64(),
    "string": pa.string(), "binary": pa.binary(), "date": pa.date32(),
    "timestamp": pa.timestamp("us"), "timestamptz": pa.timestamp("us", tz="UTC"),
}


def top_level_name_mapping(table) -> Dict[str, int]:
    raw = table.properties.get("schema.name-mapping.default")
    if not raw:
        return {f.name: f.field_id for f in table.schema().fields}
    return {name: m["field-id"] for m in json.loads(raw) if "field-id" in m for name in m.get("names", [])}


def _leaf_count(t) -> int:
    if pa.types.is_struct(t):
        return sum(_leaf_count(t.field(i).type) for i in range(t.num_fields))
    if pa.types.is_map(t):
        return _leaf_count(t.key_type) + _leaf_count(t.item_type)
    if pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
        return _leaf_count(t.value_type)
    return 1


def top_level_leaves(arrow_schema, num_columns: int) -> Dict[int, str]:
    """Parquet leaf index -> column name, for top-level primitive columns.

    Column names may contain dots (entity.guid), so a leaf's dotted path can't tell a top-level column
    from a struct member; walk the schema tree instead.
    """
    out, i = {}, 0
    for fld in arrow_schema:
        n = _leaf_count(fld.type)
        if n == 1 and not pa.types.is_nested(fld.type):
            out[i] = fld.name
        i += n
    if i != num_columns:
        raise ValueError(f"arrow schema has {i} leaves, parquet footer has {num_columns}")
    return out


def _find_field(schema, fid):
    if fid is None:
        return None
    try:
        return schema.find_field(fid)
    except ValueError:
        return None


def inspect_file(io, ref: LiveRef, schema, name_to_id: Dict[str, int]) -> dict:
    """Read one file's object size and footer. Never reads row data, except mismatched F1 columns.

    Only evidence that any reader would fail on goes into `reasons` (F3, certain): a missing object, a size
    that differs from the manifest, or bytes that don't parse as Parquet. Any other error is ours or the
    infrastructure's (permissions, throttling, timeouts, a bug here): it goes into `unchecked`, the file
    counts as not read, and the scan's coverage becomes partial.
    """
    res = {"path": ref.file_path, "rows": ref.record_count, "reasons": [], "dupColumns": [], "mismatches": [],
           "convertible": None, "unchecked": None}
    inp = io.new_input(ref.file_path)
    try:
        size = len(inp)
    except FileNotFoundError:
        res["reasons"].append("object missing from storage")
        return res
    except Exception as e:
        res["unchecked"] = f"{type(e).__name__}: {str(e)[:200]}"
        return res
    if size != ref.file_size_in_bytes:
        res["reasons"].append(f"size {size} B in storage, {ref.file_size_in_bytes} B in the manifest")
    try:
        with inp.open() as f:
            try:
                pf = pq.ParquetFile(f)
                md, arrow_schema = pf.metadata, pf.schema_arrow
            except pa.ArrowInvalid as e:  # the bytes arrived and are not valid Parquet
                res["reasons"].append(f"footer unreadable: {str(e)[:200]}")
                return res
            if res["reasons"]:
                return res
            try:
                leaves = top_level_leaves(arrow_schema, md.num_columns)
                _schema_checks(res, pf, md, arrow_schema, leaves, schema, name_to_id)
            except Exception as e:
                res.update(dupColumns=[], mismatches=[], convertible=None,
                           unchecked=f"schema check failed: {type(e).__name__}: {str(e)[:200]}")
    except FileNotFoundError:
        res["reasons"].append("object missing from storage")
    except Exception as e:
        if not res["reasons"]:
            res["unchecked"] = f"{type(e).__name__}: {str(e)[:200]}"
    return res


def _schema_checks(res, pf, md, arrow_schema, leaves, schema, name_to_id) -> None:
    file_ids = {}
    for fld in arrow_schema:
        raw = (fld.metadata or {}).get(b"PARQUET:field_id")
        if raw is not None:
            file_ids[fld.name] = int(raw)
    names = Counter(fld.name for fld in arrow_schema)
    res["dupColumns"] = sorted(n for n, c in names.items() if c > 1)
    names_by_id = defaultdict(set)
    targets = {}
    for i, name in leaves.items():
        col = md.schema.column(i)
        fid = file_ids.get(name) if file_ids else name_to_id.get(name)
        fld = _find_field(schema, fid)
        if fld is None:
            continue
        names_by_id[fid].add(name)
        itype, phys, logical = str(fld.field_type), col.physical_type, str(col.logical_type.type)
        if check_type(itype, phys, logical) == "mismatch" and name not in res["dupColumns"]:
            res["mismatches"].append({"column": name, "icebergType": itype, "parquetPhysical": phys,
                                      "parquetLogical": logical})
            targets[name] = _ARROW_TYPES.get(itype)
    for fid, group in names_by_id.items():
        if len(group) > 1:
            res["dupColumns"].append(sorted(group)[0])
    if res["mismatches"]:
        res["convertible"] = _convertible(pf, targets)


def _convertible(pf, targets: Dict[str, Optional[pa.DataType]]) -> Optional[bool]:
    """True when every value of every mismatched column converts to the Iceberg type."""
    for name, target in targets.items():
        if target is None:
            return None
        try:
            pc.cast(pf.read(columns=[name]).column(0), target, safe=True)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowTypeError):
            return False
    return True


def footer_checks(table, refs: List[LiveRef], *, max_reads: int = config.MAX_FOOTER_READS,
                  workers: int = 16) -> Tuple[List[Finding], dict]:
    todo = refs[:max_reads]
    coverage = {"coverage": "partial" if len(refs) > max_reads else "complete",
                "footerReads": len(todo), "footerCandidates": len(refs), "footerErrors": 0}
    if not todo:
        return [], coverage
    schema, name_to_id = table.schema(), top_level_name_mapping(table)
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda r: inspect_file(table.io, r, schema, name_to_id), todo))
    unchecked = [r for r in results if r["unchecked"]]
    if unchecked:
        coverage.update(coverage="partial", footerErrors=len(unchecked),
                        firstError=unchecked[0]["unchecked"])
        results = [r for r in results if not r["unchecked"]]

    findings = []
    f3 = [r for r in results if r["reasons"]]
    if f3:
        findings.append(_file_finding(
            "F3", f"{len(f3)} files can't be read: the footer is unreadable or the object size differs from the manifest.",
            [{"path": r["path"], "rows": r["rows"], "reasons": r["reasons"]} for r in f3], coverage))
    readable = [r for r in results if not r["reasons"]]
    f2 = [r for r in readable if r["dupColumns"]]
    if f2:
        findings.append(_file_finding(
            "F2", f"{len(f2)} files hold the same column twice ({', '.join(sorted({c for r in f2 for c in r['dupColumns']}))}).",
            [{"path": r["path"], "rows": r["rows"], "columns": r["dupColumns"]} for r in f2], coverage))
    f1 = [r for r in readable if r["mismatches"]]
    if f1:
        first = f1[0]["mismatches"][0]
        findings.append(_file_finding(
            "F1", f"{len(f1)} files store a column in a type the table can't read "
                  f"({first['column']}: {first['parquetPhysical']} in a {first['icebergType']} column).",
            [{"path": r["path"], "rows": r["rows"], "columns": r["mismatches"], "convertible": r["convertible"]}
             for r in f1], coverage))
    return findings, coverage


def _file_finding(code: str, summary: str, files: List[dict], coverage: dict) -> Finding:
    return Finding(code, Verdict.BLOCKED, summary, Certainty.CERTAIN, files=[f["path"] for f in files],
                   rows=sum(f["rows"] for f in files), detail=dict(coverage, files=files))
