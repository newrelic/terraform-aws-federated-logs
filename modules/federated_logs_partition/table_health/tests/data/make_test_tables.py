"""Build local Iceberg test tables for table_health (spec: 2026-11-27-table-health-spec.md).

Usage:  python -I make_test_tables.py OUT_DIR

Creates OUT_DIR/catalog.db (pyiceberg SQL catalog, SQLite) and OUT_DIR/warehouse/
(file:// warehouse), with one table per scenario in the plan's "Test tables" matrix
that can be built locally. Writes OUT_DIR/expected/<table>.json with facts measured
from the finished table, and OUT_DIR/expected/_index.json.
"""
import copy
import json
import os
import random
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pyarrow as pa
import pyarrow.parquet as pq
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.io.pyarrow import parquet_file_to_data_file
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import HourTransform
from pyiceberg.types import (BooleanType, LongType, NestedField, StringType,
                             TimestamptzType)

NS = "fed_logs_test"
NOW = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
SETTLE_HOURS = 24  # plan: settle window default
rng = random.Random(20261125)  # fixed seed: same row content every run

BASE_FIELDS = [
    NestedField(1, "id", LongType(), required=False),
    NestedField(2, "ts", TimestamptzType(), required=False),
    NestedField(3, "level", StringType(), required=False),
    NestedField(4, "message", StringType(), required=False),
    NestedField(5, "status", LongType(), required=False),
]


def set_size(df, size):
    df._data[5] = size  # DataFile.file_size_in_bytes has no setter


def clone_with_records(df, record_count):
    c = copy.copy(df)
    c._data = list(df._data)  # copy.copy shares the list; we must not touch the original reference
    c._data[4] = record_count
    return c


def hour(hours_ago):
    return NOW - timedelta(hours=hours_ago)


def rows(hour_start, n, msg_len=40, extra=None):
    """n rows, all inside one hour. msg_len controls file size (random hex: incompressible)."""
    base = hour_start.timestamp()
    cols = {
        "id": pa.array([rng.getrandbits(40) for _ in range(n)], pa.int64()),
        "ts": pa.array([datetime.fromtimestamp(base + i * 3599 / max(n, 1), timezone.utc) for i in range(n)],
                       pa.timestamp("us", tz="UTC")),
        "level": pa.array([rng.choice(["INFO", "WARN", "ERROR"]) for _ in range(n)]),
        "message": pa.array([rng.randbytes(msg_len // 2).hex() for _ in range(n)]),
        "status": pa.array([rng.choice([200, 404, 500]) for _ in range(n)], pa.int64()),
    }
    if extra:
        cols.update(extra(n))
    return pa.table(cols)


class Scenario:
    """One table plus the files we have written for it."""

    def __init__(self, catalog, root, name, fields=None, props=None):
        self.name, self.root = name, root
        self.dir = os.path.join(root, "data_files", name)
        os.makedirs(self.dir, exist_ok=True)
        schema = Schema(*(fields or BASE_FIELDS))
        spec = PartitionSpec(PartitionField(source_id=2, field_id=1000, transform=HourTransform(), name="ts_hour"))
        p = {"schema.name-mapping.default": schema.name_mapping.model_dump_json()}  # files have no field ids
        p.update(props or {})
        self.tbl = catalog.create_table(f"{NS}.{name}", schema=schema, partition_spec=spec, properties=p)
        self.files = {}  # path -> DataFile of the first reference

    def write(self, arrow_table, writer="pcg", **pq_kwargs):
        path = os.path.join(self.dir, f"{writer}-{uuid.uuid4().hex[:12]}.parquet")
        pq.write_table(arrow_table, path, **pq_kwargs)
        return path

    def datafile(self, path):
        # same function add_files uses, but we call append ourselves so duplicates are possible
        return parquet_file_to_data_file(self.tbl.io, self.tbl.metadata, "file://" + path)

    def commit(self, data_files):
        """One fast-append snapshot holding every DataFile given (may repeat a file)."""
        with self.tbl.transaction() as tx:
            with tx.update_snapshot().fast_append() as fa:
                for df in data_files:
                    fa.append_data_file(df)

    def add(self, hours_ago, n, msg_len=40, writer="pcg", **kw):
        path = self.write(rows(hour(hours_ago), n, msg_len), writer, **kw)
        df = self.datafile(path)
        self.files[path] = df
        return path, df

    def add_commit(self, *a, **k):
        path, df = self.add(*a, **k)
        self.commit([df])
        return path, df


def bulk(sc, hours_ago_list, per_hour, n=150, writer="pcg", one_commit=True, commit=True):
    dfs = []
    for h in hours_ago_list:
        for _ in range(per_hour):
            dfs.append(sc.add(h, n, writer=writer)[1])
    if not commit:
        return dfs  # caller edits files / DataFiles first, then commits
    if one_commit:
        sc.commit(dfs)
    else:
        for df in dfs:
            sc.commit([df])
    return dfs


# --- scenarios -------------------------------------------------------------------------------

def healthy(c, root):
    sc = Scenario(c, root, "healthy")
    # settled hours: one compacted file (~2 MB) + a few late files; 1 late file is >1 MB, two are <1 MB
    for h in range(26, 32):
        sc.add_commit(h, 20000, msg_len=100)  # compacted: ~2 MB
        sc.add_commit(h, 12000, msg_len=100)  # late, >1 MB
        sc.add_commit(h, 40)
        sc.add_commit(h, 25)
    # recent hours: normal ingest, many small files, inside the settle window so they must not flag
    bulk(sc, [0, 1, 2], 6, one_commit=False)
    return sc, "HEALTHY", ["no finding"]


def dup_separate(c, root):
    sc = Scenario(c, root, "dup_separate_manifests")
    dfs = bulk(sc, [30, 29, 28, 27], 10)  # 40 files, one manifest
    sc.commit([dfs[3]])    # dup 1: same file again, new commit -> new manifest
    sc.commit([dfs[17]])   # dup 2
    sc.commit([dfs[17]])   # dup 2 again (3 refs)
    return sc, "BLOCKED", ["D1 consistent"]


def dup_merged(c, root):
    sc = Scenario(c, root, "dup_merged_manifest")
    dfs = bulk(sc, [30, 29, 28, 27], 10)
    sc.commit([dfs[5], dfs[5], dfs[5]])  # 3 refs to one file inside ONE manifest
    return sc, "BLOCKED", ["D1 consistent"]


def dup_inconsistent(c, root):
    sc = Scenario(c, root, "dup_inconsistent")
    dfs = bulk(sc, [30, 29, 28, 27], 10)
    bad = clone_with_records(dfs[7], dfs[7].record_count + 5)  # second reference disagrees on row count
    sc.commit([bad])
    return sc, "BLOCKED", ["D1 inconsistent (no dedupe)"]


def dup_over_cap(c, root):
    sc = Scenario(c, root, "dup_over_cap")
    dfs = bulk(sc, [30, 29], 10)  # 20 files
    for i in (0, 1, 2, 3):  # 4 extra refs = 4/24 = 16.7% > 10% cap
        sc.commit([dfs[i]])
    return sc, "BLOCKED", ["D1 consistent", "dedupe must refuse: extra refs > 10% of live refs"]


def settled_small(c, root):
    sc = Scenario(c, root, "settled_small_files")
    bulk(sc, [40, 39, 38, 37], 14, n=120)  # 14 pcg- files <1 MB in each of 4 settled hours
    bulk(sc, [40, 39], 2, n=120, writer="other")  # non-pcg files must not be counted
    return sc, "STALLED", ["D2"]


def mismatch(c, root, name="type_mismatch_convertible", convertible=True):
    sc = Scenario(c, root, name)
    dfs = bulk(sc, [30, 29, 28, 27], 10, commit=False)
    victims = list(sc.files)[3:6]  # 3 files store status as string while the table says long
    for p in victims:
        t = pq.read_table(p)
        vals = [str(v) for v in t["status"].to_pylist()]
        if not convertible and p == victims[0]:
            vals[10] = "not-a-number"  # one value cannot become a long
        t = t.set_column(t.schema.get_field_index("status"), "status", pa.array(vals, pa.string()))
        pq.write_table(t, p)
        set_size(sc.files[p], os.path.getsize(p))  # keep F3 (size mismatch) quiet: only F1 should fire
    sc.commit(dfs)
    return sc, "BLOCKED", ["F1 type mismatch " + ("repairable" if convertible else "one value unconvertible")]


def case_collision(c, root):
    fields = BASE_FIELDS + [NestedField(6, "Host", StringType(), required=False),
                            NestedField(7, "host", StringType(), required=False)]
    sc = Scenario(c, root, "case_collision_columns", fields=fields)
    extra = lambda n: {"Host": pa.array(["a"] * n), "host": pa.array(["b"] * n)}
    dfs = []
    for h in (30, 29, 28):
        for _ in range(8):
            path = sc.write(rows(hour(h), 100, extra=extra))
            df = sc.datafile(path)
            sc.files[path] = df
            dfs.append(df)
    sc.commit(dfs)
    return sc, "BLOCKED", ["Q5"]


def rle_v2(c, root):
    fields = BASE_FIELDS + [NestedField(6, "ok", BooleanType(), required=False)]
    sc = Scenario(c, root, "rle_page_version_v2", fields=fields,
                  props={"write.parquet.page-version": "v2"})
    extra = lambda n: {"ok": pa.array([rng.random() < 0.5 for _ in range(n)])}
    dfs = []
    for h in (30, 29, 28):
        for _ in range(6):
            path = sc.write(rows(hour(h), 500, extra=extra), data_page_version="2.0")  # V2 pages, RLE booleans
            df = sc.datafile(path)
            sc.files[path] = df
            dfs.append(df)
    sc.commit(dfs)
    return sc, "WARN", ["Q4 page-version=v2"]


def truncated(c, root):
    sc = Scenario(c, root, "truncated_parquet")
    dfs = bulk(sc, [30, 29, 28, 27], 10)
    victim = list(sc.files)[12]
    size = os.path.getsize(victim)
    with open(victim, "r+b") as f:
        f.truncate(size // 2)  # footer gone; manifest still records the original size
    return sc, "BLOCKED", ["F3 unreadable footer + size mismatch"]


def duplicate_column_file(c, root):
    sc = Scenario(c, root, "duplicate_column_file")
    dfs = bulk(sc, [30, 29, 28, 27], 10, commit=False)
    victim = list(sc.files)[20]
    t = pq.read_table(victim)
    t = pa.Table.from_arrays(t.columns + [t["status"]], names=t.column_names + ["status"])  # 'status' twice
    pq.write_table(t, victim)
    set_size(sc.files[victim], os.path.getsize(victim))
    sc.commit(dfs)
    return sc, "BLOCKED", ["F2 duplicate column in file"]


def poisoned_hour(c, root):
    sc = Scenario(c, root, "poisoned_file_in_hour")
    dfs = []
    for _ in range(40):
        dfs.append(sc.add(30, 100)[1])
    victim = list(sc.files)[23]
    t = pq.read_table(victim)
    t = t.set_column(t.schema.get_field_index("status"), "status", pa.array([str(v) for v in t["status"].to_pylist()]))
    pq.write_table(t, victim)
    set_size(sc.files[victim], os.path.getsize(victim))
    sc.commit(dfs)
    return sc, "BLOCKED", ["F1 on exactly one file (the probe should name it: " + os.path.basename(victim) + ")"]


def wide_fields(ncols):
    return BASE_FIELDS + [NestedField(10 + i, f"attr_{i:04d}", StringType(), required=False) for i in range(ncols)]


def wide_extra(ncols):
    return lambda n: {f"attr_{i:04d}": pa.array([rng.randbytes(6).hex() for _ in range(n)]) for i in range(ncols)}


def bloat_manifests(c, root, ncols=600, nfiles=600):
    """Many files, each with wide column stats -> one very large manifest (scaled-down xds_chaos_1)."""
    sc = Scenario(c, root, "bloat_large_manifests", fields=wide_fields(ncols))
    # A recent hour, so D2 (settled hours) stays quiet and the table tests Q3 alone.
    seed_path = sc.write(rows(hour(2), 5, extra=wide_extra(ncols)))
    dfs = []
    for i in range(nfiles):
        p = os.path.join(sc.dir, f"pcg-bloat{i:05d}.parquet")
        shutil.copy(seed_path, p)
        df = sc.datafile(p)
        sc.files[p] = df
        dfs.append(df)
    os.remove(seed_path)
    sc.commit(dfs)
    return sc, "WARN", ["Q3 manifest size (with test thresholds)"]


def bloat_metadata(c, root, ncols=300, nsnaps=500):
    """Thousands-of-snapshots shape (scaled down): large metadata.json from snapshot + metadata log growth."""
    sc = Scenario(c, root, "bloat_large_metadata_json", fields=wide_fields(ncols),
                  props={"write.metadata.previous-versions-max": "10000", "write.metadata.delete-after-commit.enabled": "false"})
    # A recent hour, so D2 (settled hours) stays quiet and the table tests Q3 alone.
    seed_path = sc.write(rows(hour(2), 3, extra=wide_extra(ncols)))
    for i in range(nsnaps):
        p = os.path.join(sc.dir, f"pcg-snap{i:05d}.parquet")
        shutil.copy(seed_path, p)
        df = sc.datafile(p)
        sc.files[p] = df
        sc.commit([df])
    os.remove(seed_path)
    return sc, "WARN", ["Q3 metadata.json size, snapshot count (with test thresholds)"]


# --- measure what we actually built ----------------------------------------------------------

def measure(sc):
    tbl = sc.tbl
    tbl = tbl.refresh()
    df = tbl.inspect.data_files().to_pydict()
    paths = df["file_path"]
    counts = {}
    for p in paths:
        counts[p] = counts.get(p, 0) + 1
    meta_loc = tbl.metadata_location
    manifests = tbl.current_snapshot().manifests(tbl.io) if tbl.current_snapshot() else []
    small_by_hour = {}
    for p, size, part in zip(paths, df["file_size_in_bytes"], df["partition"]):
        if os.path.basename(p).startswith("pcg-") and size < 1_000_000:
            key = str(part["ts_hour"])
            small_by_hour[key] = small_by_hour.get(key, 0) + 1
    on_disk_missing = [p for p in set(paths) if not os.path.exists(p.replace("file://", ""))]
    return {
        "table": f"{NS}.{sc.name}",
        "live_references": len(paths),
        "distinct_files": len(counts),
        "extra_references": len(paths) - len(counts),
        "extra_reference_pct": round(100 * (len(paths) - len(counts)) / len(paths), 2) if paths else 0,
        "duplicated_files": {os.path.basename(p): n for p, n in counts.items() if n > 1},
        "live_rows_from_manifests": sum(df["record_count"]),
        "snapshots": len(tbl.metadata.snapshots),
        "metadata_log_entries": len(tbl.metadata.metadata_log),
        "metadata_json_bytes": os.path.getsize(meta_loc.replace("file://", "")),
        "manifest_count": len(manifests),
        "manifest_bytes_total": sum(m.manifest_length for m in manifests),
        "manifest_bytes_largest": max((m.manifest_length for m in manifests), default=0),
        "schema_columns": len(tbl.schema().fields),
        "properties": {k: v for k, v in tbl.properties.items() if k != "schema.name-mapping.default"},
        "pcg_files_under_1mb_by_hour_partition": small_by_hour,
        "missing_on_disk": on_disk_missing,
    }


def main(out):
    out = os.path.abspath(out)
    if os.path.exists(out) and os.listdir(out):
        sys.exit(f"{out} is not empty; give a new directory")
    os.makedirs(os.path.join(out, "expected"))
    catalog = SqlCatalog("local", uri=f"sqlite:///{out}/catalog.db", warehouse=f"file://{out}/warehouse")
    catalog.create_namespace(NS)

    builders = [healthy, dup_separate, dup_merged, dup_inconsistent, dup_over_cap, settled_small,
                lambda c, r: mismatch(c, r, "type_mismatch_convertible", True),
                lambda c, r: mismatch(c, r, "type_mismatch_unconvertible", False),
                case_collision, rle_v2, truncated, duplicate_column_file, poisoned_hour,
                bloat_manifests, bloat_metadata]
    index = {"generated_at": datetime.now(timezone.utc).isoformat(), "now_floor_hour": NOW.isoformat(),
             "settle_window_hours": SETTLE_HOURS, "tables": {}}
    for b in builders:
        sc, verdict, findings = b(catalog, out)
        m = measure(sc)
        m["expected_verdict"], m["expected_findings"] = verdict, findings
        with open(os.path.join(out, "expected", f"{sc.name}.json"), "w") as f:
            json.dump(m, f, indent=2)
        index["tables"][sc.name] = {"verdict": verdict, "findings": findings, "refs": m["live_references"],
                                    "extra_refs": m["extra_references"], "manifests": m["manifest_count"],
                                    "metadata_json_bytes": m["metadata_json_bytes"]}
        print(f"{sc.name:32s} {verdict:8s} refs={m['live_references']:5d} extra={m['extra_references']:2d} "
              f"manifests={m['manifest_count']:4d} metadata.json={m['metadata_json_bytes']:>9,d}B")
    with open(os.path.join(out, "expected", "_index.json"), "w") as f:
        json.dump(index, f, indent=2)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
