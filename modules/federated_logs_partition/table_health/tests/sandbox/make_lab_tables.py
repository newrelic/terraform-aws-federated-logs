"""Build the induced-fault tables for one lab setup in S3 and the Glue catalog.

Usage: python -I make_lab_tables.py --kind dup|file|infra --region R --bucket B --database D --work DIR

Reuses the scenario builders in tests/data/make_test_tables.py unchanged. Only storage differs: each
Parquet file is written under DIR first, its DataFile is read from the local copy, and the file is then
uploaded to s3://B/D/<table>/data/. Identical files (the bloat seeds) become server-side copies.
Table names, locations and default properties follow the partition module, so the module's
table health roles cover them. Needs pyiceberg 0.12 with Glue support and AWS credentials.
"""
import argparse
import copy
import hashlib
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
import pyarrow as pa
import pyarrow.parquet as pq
from pyiceberg.catalog import load_catalog
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.transforms import HourTransform

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data"))
import make_test_tables as mtt  # noqa: E402

# The partition module's default_iceberg_params (locals.tf), without the snapshot-expiry age: the lab
# runs no retention optimizer.
MODULE_PROPERTIES = {
    "format": "parquet",
    "write.parquet.compression-codec": "zstd",
    "write.target-file-size-bytes": "33554432",
    "write.metadata.delete-after-commit.enabled": "true",
    "write.metadata.previous-versions-max": "10",
    "write.parquet.row-group-size-bytes": "12582912",
    "write.parquet.page-size-bytes": "1048576",
    "commit.manifest-merge.enabled": "true",
    "commit.manifest.target-size-bytes": "8388608",
    "commit.manifest.min-count-to-merge": "10",
}

STATE = {}  # set in main(): kind, bucket, database, s3 client, table name for the builder now running


def table_name(scenario: str) -> str:
    return f"newrelic_fed_logs_th_lab_{STATE['kind']}_log_{scenario}"


class S3Scenario(mtt.Scenario):
    """mtt.Scenario with an S3 location in the Glue catalog. Builders keep working on local paths."""

    def __init__(self, catalog, root, name, fields=None, props=None):
        self.name, self.root = STATE["scenario"], root
        self.dir = os.path.join(root, "data_files", self.name)
        os.makedirs(self.dir, exist_ok=True)
        schema = Schema(*(fields or mtt.BASE_FIELDS))
        spec = PartitionSpec(PartitionField(source_id=2, field_id=1000, transform=HourTransform(), name="ts_hour"))
        p = dict(MODULE_PROPERTIES)
        p["schema.name-mapping.default"] = schema.name_mapping.model_dump_json()
        p.update(props or {})
        tname = table_name(self.name)
        self.location = f"s3://{STATE['bucket']}/{STATE['database']}/{tname}"
        self.tbl = catalog.create_table(f"{STATE['database']}.{tname}", schema=schema, partition_spec=spec,
                                        location=self.location, properties=p)
        self.files = {}
        self.clones = {}  # remote key -> remote key it is a server-side copy of

    def commit(self, data_files):
        start = time.time()
        super().commit(data_files)
        STATE["commits"] = STATE.get("commits", 0) + 1
        STATE["commit_seconds"] = STATE.get("commit_seconds", 0) + time.time() - start

    def remote(self, local_path: str) -> str:
        return f"{self.location}/data/{os.path.basename(local_path)}"

    def datafile(self, path):
        df = mtt.parquet_file_to_data_file(self.tbl.io, self.tbl.metadata, "file://" + path)
        df._data[1] = self.remote(path)  # DataFile.file_path has no setter
        return df

    def clone(self, seed_path, seed_df, n_clones, prefix="pcg-"):
        """n_clones DataFiles that point at server-side copies of one seed file."""
        out = []
        seed_key = self.remote(seed_path)
        for i in range(n_clones):
            df = copy.copy(seed_df)
            df._data = list(seed_df._data)
            df._data[1] = f"{self.location}/data/{prefix}{self.name.replace('_', '')[:10]}{i:06d}.parquet"
            self.clones[df._data[1]] = seed_key
            out.append(df)
        return out


def _key(s3_uri):
    return s3_uri.split("/", 3)[3]


def sync(sc):
    """Upload every local file (after the builder's edits), then make the server-side copies."""
    s3, bucket = STATE["s3"], STATE["bucket"]
    seen = {}
    jobs = []
    for name in sorted(os.listdir(sc.dir)):
        local = os.path.join(sc.dir, name)
        digest = hashlib.md5(open(local, "rb").read()).hexdigest()
        target = _key(sc.remote(local))
        if digest in seen:
            jobs.append(("copy", seen[digest], target))
        else:
            seen[digest] = target
            jobs.append(("put", local, target))
    for target, source in sc.clones.items():
        jobs.append(("copy", _key(source), _key(target)))

    def run(job):
        kind, src, dst = job
        if kind == "put":
            s3.upload_file(src, bucket, dst)
        else:
            s3.copy_object(Bucket=bucket, Key=dst, CopySource={"Bucket": bucket, "Key": src})

    puts = [j for j in jobs if j[0] == "put"]
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(run, puts))
        list(pool.map(run, [j for j in jobs if j[0] == "copy"]))
    return len(puts), len(jobs) - len(puts)


# --- infra scenarios: resource pressure on the compactor ---------------------------------------


def wide_files(c, root, ncols=4000, nfiles=300):
    """Very wide rows: every compaction task reads and writes ncols column chunks per file."""
    sc = mtt.Scenario(c, root, "wide_files", fields=mtt.wide_fields(ncols))
    seed = sc.write(mtt.rows(mtt.hour(30), 20, extra=mtt.wide_extra(ncols)))
    dfs = [sc.datafile(seed)] + sc.clone(seed, sc.datafile(seed), nfiles - 1)
    sc.commit(dfs)
    return sc, "HEALTHY", [f"compaction may fail on resources: {ncols} columns x {nfiles} files in one hour"]


def huge_values(c, root, nfiles=6, value_bytes=1_200_000_000):
    """One ~1.2 GB string per file. It compresses to almost nothing in S3 but expands in the compactor's
    memory, where a single value close to Java's 2 GB array limit should break page encoding."""
    sc = mtt.Scenario(c, root, "huge_values")
    dfs = []
    for i in range(nfiles):
        t = mtt.rows(mtt.hour(30), 1)
        big = pa.array(["a" * value_bytes], pa.large_string())
        t = t.set_column(t.schema.get_field_index("message"), "message", big)
        path = os.path.join(sc.dir, f"pcg-huge{i:08d}.parquet")
        pq.write_table(t, path, compression="zstd")
        del t, big
        df = sc.datafile(path)
        sc.files[path] = df
        dfs.append(df)
    sc.commit(dfs)
    return sc, "HEALTHY", ["compaction may fail on memory: a 1.2 GB value per file (a file problem our checks can't see)"]


def healthy(c, root):
    """mtt.healthy's files, committed one hour at a time: the same verdict with 9 commits instead of 42."""
    sc = mtt.Scenario(c, root, "healthy")
    for h in range(26, 32):
        sc.commit([sc.add(h, 20000, msg_len=100)[1], sc.add(h, 12000, msg_len=100)[1], sc.add(h, 40)[1],
                   sc.add(h, 25)[1]])
    for h in (0, 1, 2):
        sc.commit(mtt.bulk(sc, [h], 6, commit=False))
    return sc, "HEALTHY", ["no finding"]


def wide_stats_manifests(c, root):
    """Manifests bloated by per-column stats on a wide schema (a scaled-down xds_chaos_1)."""
    return mtt.bloat_manifests(c, root, ncols=1200, nfiles=1500)


SCENARIOS = {
    "dup": [("federated", healthy), ("dup_separate_manifests", mtt.dup_separate),
            ("dup_merged_manifest", mtt.dup_merged), ("dup_inconsistent", mtt.dup_inconsistent),
            ("dup_over_cap", mtt.dup_over_cap)],
    "file": [("federated", healthy), ("settled_small_files", mtt.settled_small),
             ("type_mismatch_convertible", lambda c, r: mtt.mismatch(c, r, "x", True)),
             ("type_mismatch_unconvertible", lambda c, r: mtt.mismatch(c, r, "x", False)),
             ("case_collision_columns", mtt.case_collision), ("rle_page_version_v2", mtt.rle_v2),
             ("truncated_parquet", mtt.truncated), ("duplicate_column_file", mtt.duplicate_column_file),
             ("poisoned_file_in_hour", mtt.poisoned_hour)],
    "infra": [("federated", healthy), ("role_denied", healthy), ("wide_files", wide_files),
              ("huge_values", huge_values), ("wide_stats_manifests", wide_stats_manifests)],
}


def dilute(catalog, args):
    """Append healthy pcg- files to an existing lab table, in an hour that hasn't settled.

    The lab tables are small, so one bad file is a few percent of their rows and every fix refuses on its
    limits. Real tables hold millions of rows; this brings a lab table to a realistic proportion.
    """
    name = table_name(args.dilute)
    table = catalog.load_table(f"{args.database}.{name}")
    local_dir = os.path.join(args.work, "dilute", args.dilute)
    os.makedirs(local_dir, exist_ok=True)
    dfs = []
    for i in range(args.dilute_files):
        path = os.path.join(local_dir, f"pcg-dilute{int(time.time())}{i:04d}.parquet")
        pq.write_table(mtt.rows(mtt.hour(3), args.dilute_rows), path)
        df = mtt.parquet_file_to_data_file(table.io, table.metadata, "file://" + path)
        remote = f"{table.location()}/data/{os.path.basename(path)}"
        STATE["s3"].upload_file(path, STATE["bucket"], _key(remote))
        df._data[1] = remote
        dfs.append(df)
    with table.transaction() as tx:
        with tx.update_snapshot().fast_append() as fa:
            for df in dfs:
                fa.append_data_file(df)
    print(f"diluted   {args.database}.{name}: +{len(dfs)} files, +{len(dfs) * args.dilute_rows} rows", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kind", required=True, choices=sorted(SCENARIOS))
    ap.add_argument("--region", required=True)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--database", required=True)
    ap.add_argument("--work", required=True, help="local directory for the Parquet files and expected/*.json")
    ap.add_argument("--only", nargs="*", help="scenario names to build (default: all for the kind)")
    ap.add_argument("--dilute", metavar="SCENARIO", help="append healthy files to this existing table instead")
    ap.add_argument("--dilute-files", type=int, default=10)
    ap.add_argument("--dilute-rows", type=int, default=1000)
    args = ap.parse_args()

    STATE.update(kind=args.kind, bucket=args.bucket, database=args.database,
                 s3=boto3.client("s3", region_name=args.region))
    mtt.Scenario = S3Scenario  # the builders construct mtt.Scenario by name
    catalog = load_catalog("glue", **{"type": "glue", "glue.region": args.region, "s3.region": args.region})
    os.makedirs(os.path.join(args.work, "expected"), exist_ok=True)
    if args.dilute:
        dilute(catalog, args)
        return

    for scenario, build in SCENARIOS[args.kind]:
        if args.only and scenario not in args.only:
            continue
        name = table_name(scenario)
        done = os.path.join(args.work, "expected", f"{name}.json")
        if os.path.exists(done) and _exists(catalog, args.database, name):
            print(f"exists    {args.database}.{name}", flush=True)
            continue
        for attempt in (1, 2, 3):
            _drop(catalog, args.database, name, args.work, scenario)  # a partial table from a failed run
            STATE.update(scenario=scenario, commits=0, commit_seconds=0)
            start = time.time()
            try:
                sc, verdict, findings = build(catalog, args.work)
                puts, copies = sync(sc)
                break
            except OSError as e:  # network: rebuild the scenario from nothing rather than retry a commit
                print(f"retrying  {scenario} after {type(e).__name__}: {str(e)[:160]}", flush=True)
                if attempt == 3:
                    raise
                time.sleep(30)
        doc = {"table": f"{args.database}.{name}", "scenario": scenario, "expected_verdict": verdict,
               "expected_findings": findings, "location": sc.location, "uploaded": puts, "copied": copies,
               "generated_at": mtt.NOW.isoformat()}
        with open(done, "w") as f:  # written last: marks the table complete
            json.dump(doc, f, indent=2)
        print(f"created   {args.database}.{name:64} {verdict:8} files: {puts} uploaded, {copies} copied; "
              f"{STATE['commits']} commits in {STATE['commit_seconds']:.0f}s; {time.time() - start:.0f}s total",
              flush=True)


def _exists(catalog, database, name) -> bool:
    try:
        catalog.load_table(f"{database}.{name}")
        return True
    except NoSuchTableError:
        return False


def _drop(catalog, database, name, work, scenario):
    """Remove a table, every object under its location, and its local files. Only lab tables reach here."""
    assert name.startswith("newrelic_fed_logs_th_lab_") and database.startswith("th_lab_")
    if _exists(catalog, database, name):
        catalog.drop_table(f"{database}.{name}")
        print(f"dropped   {database}.{name} (incomplete)", flush=True)
    bucket = boto3.resource("s3", region_name=STATE["s3"].meta.region_name).Bucket(STATE["bucket"])
    bucket.objects.filter(Prefix=f"{database}/{name}/").delete()
    shutil.rmtree(os.path.join(work, "data_files", scenario), ignore_errors=True)


if __name__ == "__main__":
    main()
