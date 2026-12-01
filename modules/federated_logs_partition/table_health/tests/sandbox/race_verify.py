"""After race_dedupe.py: is the table whole? Read-only.

  1. No file is referenced more than once (D1 is gone).
  2. Every snapshot since --since is an append, our dedupe (overwrite with nr.table-health.* properties),
     or Glue compaction (replace). Anything else is a writer we did not expect.
  3. Exactly once: no load row (`race load <n>`) appears twice, and n has no gaps below its maximum.
     Stop the load and let the pipeline drain first, and check the sender never restarted (n restarts at 0).

    cred aws logging-sandbox -- bash -c 'eval "$(aws configure export-credentials --format env)" &&
        .venv-pinned/bin/python -I tests/sandbox/race_verify.py <db>.<table> --since <snapshot id>'
"""
import argparse
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import readonly_check  # noqa: E402


def _runs(vals):
    """Sorted integers as (first, last) runs of consecutive values."""
    out = []
    for v in vals:
        if out and v == out[-1][1] + 1:
            out[-1] = (out[-1][0], v)
        else:
            out.append((v, v))
    return out


def main(argv) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("table")
    p.add_argument("--since", type=int, required=True, help="snapshot id the race started from")
    p.add_argument("--raw", default="", metavar="LO-HI,...",
                   help="also find these n ranges in every .pcg-df.parquet object under the table's data/, live or not")
    args = p.parse_args(argv)
    readonly_check.guard()

    import pyarrow.compute as pc
    from pyiceberg.catalog import load_catalog
    from table_health import config
    from table_health.aws.glue_job import environment_from_job_arguments
    from table_health.cli import catalog_properties
    from table_health.walk import walk

    env = environment_from_job_arguments([sys.argv[0]], os.environ)
    name, props = catalog_properties(env)
    t = load_catalog(name, **props).load_table(args.table)
    ok = True

    w = walk(t)
    print(f"1. live refs {len(w.refs)}, files referenced more than once: {len(w.duplicates)}")
    ok &= not w.duplicates

    ops = Counter()
    unexpected = []
    snap = t.current_snapshot()
    while snap is not None and snap.snapshot_id != args.since:
        props_ = snap.summary.additional_properties if snap.summary else {}
        op = snap.summary.operation.value if snap.summary else "unknown"
        if op == "append":
            kind = "inject" if "nr.table-health-lab.inject" in props_ else "worker"
        elif op == "overwrite" and props_.get(config.PROP_ACTION) == "dedupe":
            kind = "dedupe"
        elif op == "replace":
            kind = "replace"
        else:
            kind = f"UNEXPECTED {op}"
            unexpected.append((snap.snapshot_id, op, dict(props_)))
        ops[kind] += 1
        snap = t.snapshot_by_id(snap.parent_snapshot_id) if snap.parent_snapshot_id is not None else None
    reached = snap is not None
    print(f"2. snapshots since {args.since}: {dict(ops)}; history reaches the start: {reached}")
    for u in unexpected:
        print("   unexpected:", u)
    ok &= reached and not unexpected

    # The sequence is read from `message` ("race load <n>"): a gateway pod's first batch after it sat idle
    # writes new attribute names to the attributes blob only (NR-656697), so race_seq can be null there.
    # Each live file is read directly: pyiceberg 0.10's scan().to_arrow() needs pa.types.is_string_view,
    # which pyarrow 14 (the Glue pin) lacks.
    import pyarrow.parquet as pq
    from pyarrow import fs as pafs

    s3 = pafs.S3FileSystem(region=env.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2")
    values = Counter()
    rows = 0
    per_file = []
    for m in t.current_snapshot().manifests(t.io):
        for e in m.fetch_manifest_entry(t.io, discard_deleted=True):
            path = e.data_file.file_path
            col = pq.read_table(path.split("://", 1)[1], columns=["message"], filesystem=s3).column("message")
            col = pc.drop_null(col)
            seq = col.filter(pc.starts_with(col, "race load "))
            vals = sorted(int(v[len("race load "):]) for v in seq.to_pylist())
            rows += len(vals)
            values.update(vals)
            per_file.append((path, e.data_file.partition, e.snapshot_id, vals))
    repeated = {k: n for k, n in values.items() if n > 1}
    top = max(values) if values else -1
    missing = top + 1 - len(values)
    print(f"3. load rows {rows:,}, distinct n {len(values):,}, repeated {len(repeated)}, "
          f"missing below max {missing:,} (max {top:,})")
    if repeated or missing:
        rep_runs, miss_runs = _runs(sorted(repeated)), _runs(sorted(set(range(top + 1)) - set(values)))
        print(f"   repeated runs ({len(rep_runs)}):", rep_runs)
        print(f"   missing runs ({len(miss_runs)}): ", miss_runs)
        for path, part, sid, vals in per_file:
            s = t.snapshot_by_id(sid)
            how = (f"{s.summary.operation.value} at {s.timestamp_ms}" if s and s.summary else "expired snapshot")
            print(f"   file {os.path.basename(path)} {part} added by {sid} ({how}): {len(vals):,} rows, "
                  f"runs {_runs(vals)[:6]}")
    ok &= not repeated and missing == 0

    if args.raw:
        import boto3

        ranges = [tuple(int(x) for x in r.split("-")) for r in args.raw.split(",")]
        bucket, prefix = t.location()[len("s3://"):].split("/", 1)
        pages = boto3.client("s3").get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/data/")
        live = {pf[0] for pf in per_file}
        scanned = 0
        for page in pages:
            for obj in page.get("Contents", []):
                if not obj["Key"].endswith(".pcg-df.parquet"):
                    continue
                scanned += 1
                col = pq.read_table(f"{bucket}/{obj['Key']}", columns=["message"], filesystem=s3).column("message")
                col = pc.drop_null(col)
                vals = [int(v[len("race load "):]) for v in col.filter(pc.starts_with(col, "race load ")).to_pylist()]
                hits = {f"{lo}-{hi}": sum(lo <= v <= hi for v in vals) for lo, hi in ranges}
                if any(hits.values()):
                    print(f"   raw {obj['Key'].rsplit('/', 1)[1]} {obj['LastModified']:%H:%M:%S} rows {len(vals)} "
                          f"live={'s3://' + bucket + '/' + obj['Key'] in live} hits {hits}")
        print(f"   raw files scanned: {scanned}")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
