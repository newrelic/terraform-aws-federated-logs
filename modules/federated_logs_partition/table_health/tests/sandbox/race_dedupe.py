"""Spec PR 7 sandbox step: run `fix dedupe --apply` on a live table while the commit worker appends to it.

Each round injects duplicate references (a fast append of files the table already holds, the fault the
commit worker's retries create), then runs the real CLI dedupe. Run it only against a setup made for this.

    cred aws logging-sandbox -- bash -c 'eval "$(aws configure export-credentials --format env)" &&
        .venv-pinned/bin/python -I tests/sandbox/race_dedupe.py <db>.<table> --rounds 15 --out <dir>'
"""
import argparse
import contextlib
import io
import json
import os
import random
import sys
import time
from datetime import datetime, timezone

INJECT_PROP = "nr.table-health-lab.inject"


def load(env, ident):
    from pyiceberg.catalog import load_catalog
    from table_health.cli import catalog_properties

    name, props = catalog_properties(env)
    return load_catalog(name, **props).load_table(ident)


def inject(table, files: int, label: str, rng: random.Random, tries: int = 12):
    """Fast-append `files` live data files a second time. Returns (snapshot id, paths, attempts).

    The scan is slow from a laptop and the worker commits every few seconds, so the files are picked once
    and only refresh-and-commit is retried. A non-append since the scan (Glue compaction) may have rewritten
    a picked file, and re-adding a rewritten file would duplicate its rows without a second reference, so
    then the files are picked again.
    """
    from pyiceberg.exceptions import CommitFailedException
    from table_health.fixes.invariants import only_appends_since

    base = picks = None
    for attempt in range(1, tries + 1):
        table = table.refresh()
        if base is None or not only_appends_since(table, base):
            base = table.current_snapshot().snapshot_id
            live = [t.file for t in table.scan(snapshot_id=base).plan_files() if t.file.record_count > 0]
            picks = rng.sample(live, min(files, len(live)))
            table = table.refresh()
            if not only_appends_since(table, base):
                continue
        try:
            with table.transaction() as tx:
                with tx.update_snapshot(snapshot_properties={INJECT_PROP: label}).fast_append() as fa:
                    for df in picks:
                        fa.append_data_file(df)
        except CommitFailedException:
            time.sleep(0.5)  # the worker just committed: its next commit is furthest away now
            continue
        snap = table.refresh().current_snapshot()
        return snap.snapshot_id, [df.file_path for df in picks], attempt
    raise RuntimeError(f"injection lost {tries} races in a row")


def main(argv) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("table", metavar="<db>.<table>")
    p.add_argument("--rounds", type=int, default=15)
    p.add_argument("--files", type=int, default=3, help="duplicate references injected per round")
    p.add_argument("--gap", type=float, nargs=2, default=(20, 60), metavar=("MIN", "MAX"))
    p.add_argument("--out", required=True)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--refusal-retries", type=int, default=10)
    args = p.parse_args(argv)

    from table_health.aws.glue_job import environment_from_job_arguments
    from table_health.cli import main as cli_main

    os.makedirs(args.out, exist_ok=True)
    env = environment_from_job_arguments([sys.argv[0]], os.environ)
    env["TABLE_HEALTH_REPORT_DIR"] = args.out
    rng = random.Random(args.seed)
    table = load(env, args.table)
    start = table.current_snapshot()
    log = open(os.path.join(args.out, "rounds.jsonl"), "a")
    print(f"start snapshot {start.snapshot_id} total-records {start.summary.additional_properties.get('total-records')}")
    for r in range(1, args.rounds + 1):
        label = f"round-{r}"
        snap_id, paths, inject_attempts = inject(table, args.files, label, rng)
        t0 = time.monotonic()
        refusals = 0
        while True:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main(["fix", "dedupe", args.table, "--apply"], env)
            text = buf.getvalue()
            # Refused (exit 2) is the 10% cap right after Glue compaction shrank the table: wait for appends.
            if code != 2 or refusals >= args.refusal_retries:
                break
            refusals += 1
            time.sleep(30)
        elapsed = time.monotonic() - t0
        with open(os.path.join(args.out, f"{label}.txt"), "w") as f:
            f.write(text)
        row = {"round": r, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "inject_snapshot": snap_id,
               "inject_attempts": inject_attempts, "files": [os.path.basename(x) for x in paths], "exit": code,
               "refusals": refusals,
               "seconds": round(elapsed, 1), "conflicts": text.count("commit conflict"),
               "verified": "verified" in text, "nothing": "nothing to" in text}
        log.write(json.dumps(row) + "\n")
        log.flush()
        print(json.dumps(row), flush=True)
        if code != 0:
            print(text[-2000:])
            return code
        time.sleep(rng.uniform(*args.gap))
    end = load(env, args.table).current_snapshot()
    print(f"end snapshot {end.snapshot_id} total-records {end.summary.additional_properties.get('total-records')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
