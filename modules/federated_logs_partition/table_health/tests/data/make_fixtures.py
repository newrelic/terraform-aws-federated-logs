"""Build JSON fixtures for the checks that can't be real local tables.

Usage:  python -I make_fixtures.py OUT_DIR

  optimizer_states/  Glue GetTableOptimizer + ListTableOptimizerRuns responses (Q1, rearm guards, R1/R2).
                     Validated against botocore's Glue service model, so the field names are the real ones.
  snapshot_logs/     Snapshot histories for Q2 (append vs replace timing).

Every timestamp is relative to GENERATED_AT, stored in each file, so a test can freeze its clock to that value.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import botocore.session
from botocore.validate import ParamValidator

NOW = datetime.now(timezone.utc).replace(microsecond=0)
ROLE = "arn:aws:iam::111122223333:role/acme-glue-optimizer"
DB = "fed_logs_acme"
glue = botocore.session.get_session().get_service_model("glue")


def iso(dt):
    return dt.isoformat()


def ago(**kw):
    return NOW - timedelta(**kw)


def validate(shape_name, doc):
    """Fail loudly if a fixture isn't a valid Glue response shape."""
    def fix(v):  # ISO strings -> datetime so the validator sees real timestamps
        if isinstance(v, dict):
            return {k: fix(x) for k, x in v.items()}
        if isinstance(v, list):
            return [fix(x) for x in v]
        if isinstance(v, str) and len(v) > 19 and v[4] == "-" and v[10] == "T":
            return datetime.fromisoformat(v)
        return v
    rep = ParamValidator().validate(fix(doc), glue.shape_for(shape_name))
    if rep.has_errors():
        raise SystemExit(f"{shape_name}: {rep.generate_report()}")


def run(event, start, minutes=20, error=None, files=0, bytes_=0, kind="compaction"):
    r = {"eventType": event, "startTimestamp": iso(start)}
    if event in ("completed", "failed"):
        r["endTimestamp"] = iso(start + timedelta(minutes=minutes))
    if error:
        r["error"] = error
    if kind == "compaction":
        m = {"NumberOfBytesCompacted": bytes_, "NumberOfFilesCompacted": files, "NumberOfDpus": 2, "JobDurationInHour": 0.33}
        r["compactionMetrics"] = {"IcebergMetrics": dict(m, DpuHours=0.66)}
        r["metrics"] = {k: str(v) for k, v in m.items()}  # legacy block: Glue models these as strings
        r["compactionStrategy"] = "binpack"
    elif kind == "retention":
        r["retentionMetrics"] = {"IcebergMetrics": {"NumberOfDataFilesDeleted": 10, "NumberOfManifestFilesDeleted": 2,
                                                    "NumberOfManifestListsDeleted": 2, "DpuHours": 0.1, "NumberOfDpus": 1,
                                                    "JobDurationInHour": 0.1}}
    return r


def config(kind, enabled=True):
    c = {"roleArn": ROLE, "enabled": enabled, "vpcConfiguration": {"glueConnectionName": "acme-glue-vpc-conn"}}
    if kind == "compaction":  # non-default values on purpose: R1 must see them survive a re-arm
        c["compactionConfiguration"] = {"icebergConfiguration": {"strategy": "binpack", "minInputFiles": 7, "deleteFileThreshold": 3}}
    elif kind == "retention":
        c["retentionConfiguration"] = {"icebergConfiguration": {"snapshotRetentionPeriodInDays": 5, "numberOfSnapshotsToRetain": 3,
                                                               "cleanExpiredFiles": True, "runRateInHours": 6}}
    elif kind == "orphan_file_deletion":
        c["orphanFileDeletionConfiguration"] = {"icebergConfiguration": {"orphanFileRetentionPeriodInDays": 3,
                                                                         "location": "s3://newrelic-fed-logs-acme-data/logs_app/",
                                                                         "runRateInHours": 24}}
    return c


def case(table, kind, enabled, runs, expect, note):
    """runs: newest first, as ListTableOptimizerRuns returns them."""
    get = {"CatalogId": "111122223333", "DatabaseName": DB, "TableName": table,
           "TableOptimizer": {"type": kind, "configuration": config(kind, enabled), "configurationSource": "USER"}}
    if runs:
        get["TableOptimizer"]["lastRun"] = runs[0]
    lst = {"CatalogId": "111122223333", "DatabaseName": DB, "TableName": table, "TableOptimizerRuns": runs}
    validate("GetTableOptimizerResponse", get)
    validate("ListTableOptimizerRunsResponse", lst)
    return {"generated_at": iso(NOW), "note": note, "expected": expect,
            "get_table_optimizer": get, "list_table_optimizer_runs": lst}


ERR = "Invalid REPLACE operation: 2400 added records > 2310 replaced records"
OK = dict(files=180, bytes_=5_800_000_000)

OPTIMIZER_CASES = {
    # Q1 variants (plan: "Optimizer states: suspended, disabled, healthy, never run, run in progress")
    "compaction_suspended": case("logs_app", "compaction", True,
        [run("failed", ago(hours=5, minutes=12), error=ERR), run("failed", ago(hours=6, minutes=12), error=ERR),
         run("failed", ago(hours=7, minutes=12), error=ERR), run("failed", ago(hours=8, minutes=12), error=ERR),
         run("completed", ago(hours=9, minutes=12), **OK)],
        {"check": "Q1", "verdict": "BLOCKED", "reason": "4 consecutive failures, enabled=true, no run for 5h12m (>3h): suspended"},
        "The silent-suspension case from cf_logs.partial_compaction_probe. rearm must refuse if D1 also fires."),
    "compaction_disabled": case("logs_infra", "compaction", False,
        [run("completed", ago(days=2), **OK)],
        {"check": "Q1", "verdict": "WARN", "reason": "optimizer disabled"}, "enabled=false"),
    "compaction_healthy": case("logs_audit", "compaction", True,
        [run("completed", ago(minutes=40), **OK), run("completed", ago(hours=1, minutes=40), **OK), run("completed", ago(hours=2, minutes=40), **OK)],
        {"check": "Q1", "verdict": "HEALTHY", "reason": "recent completed runs"}, ""),
    "compaction_never_run": case("logs_new", "compaction", True, [],
        {"check": "Q1", "verdict": "WARN if the table has data older than SETTLE_WINDOW_HOURS, else no finding",
         "reason": "no runs yet"}, "The spec decides: WARN only when data is older than the settle window."),
    "compaction_in_progress": case("logs_app", "compaction", True,
        [run("in_progress", ago(minutes=7)), run("failed", ago(hours=1), error=ERR), run("failed", ago(hours=2), error=ERR)],
        {"check": "Q1", "verdict": "WARN", "reason": "2 failures before the in-progress run", "rearm_guard": "refuse: a run is in progress"},
        "rearm step 1 must refuse while a run is in progress."),
    "compaction_two_failures": case("logs_app", "compaction", True,
        [run("failed", ago(hours=1), error=ERR), run("failed", ago(hours=2), error=ERR), run("completed", ago(hours=3), **OK)],
        {"check": "Q1", "verdict": "WARN", "reason": "2 consecutive failures"}, "WARN boundary (2); BLOCKED starts at 4."),
    "compaction_three_failures": case("logs_app", "compaction", True,
        [run("failed", ago(hours=1), error=ERR), run("failed", ago(hours=2), error=ERR), run("failed", ago(hours=3), error=ERR),
         run("completed", ago(hours=4), **OK)],
        {"check": "Q1", "verdict": "WARN", "reason": "3 consecutive failures: WARN at 2 and 3, BLOCKED at 4"}, "Boundary between 2 and 4."),
    "compaction_completed_but_empty": case("stg_bouncy_robot", "compaction", True,
        [run("completed", ago(hours=i, minutes=30), files=0, bytes_=0) for i in range(1, 6)],
        {"check": "Q1 passes, Q2 catches it", "verdict": "STALLED", "reason": "runs complete but compact 0 files"},
        "Pair with snapshot_logs/q2_stalled.json: Q1 alone sees healthy runs."),
}

# Q2: snapshot histories (what the snapshot log gives you: id, time, operation)
def snaps(spec):
    return [{"snapshot_id": 1000 + i, "timestamp": iso(ago(hours=h, minutes=m)), "operation": op}
            for i, (h, m, op) in enumerate(spec)]


SNAPSHOT_CASES = {
    "q2_healthy": ({"flag": False, "reason": "replace snapshot within 6h"},
                   [(0, 5, "append"), (0, 20, "append"), (1, 0, "replace"), (2, 0, "replace"), (2, 10, "append"), (4, 0, "replace")]),
    "q2_stalled": ({"flag": True, "verdict": "STALLED", "reason": "append in last hour, last replace 9h ago"},
                   [(0, 5, "append"), (0, 30, "append"), (1, 0, "append"), (9, 0, "replace"), (10, 0, "append")]),
    "q2_no_recent_append": ({"flag": False, "reason": "no append in the last hour, so nothing to compact"},
                            [(2, 0, "append"), (9, 0, "replace")]),
    "q2_short_history": ({"flag": False, "report": "insufficient history",
                          "reason": "snapshot expiry hides older history: report it, don't guess"},
                         [(0, 5, "append"), (1, 0, "append"), (3, 0, "append")]),
    "q2_boundary_just_inside": ({"flag": False, "reason": "last replace 5h50m ago: inside the 6h window"},
                                [(0, 10, "append"), (5, 50, "replace")]),
    "q2_boundary_just_outside": ({"flag": True, "verdict": "STALLED", "reason": "last replace 6h10m ago: outside the 6h window"},
                                 [(0, 10, "append"), (6, 10, "replace")]),
}

def main(out):
    out = os.path.abspath(out)
    for d in ("optimizer_states", "snapshot_logs"):
        os.makedirs(os.path.join(out, d), exist_ok=True)

    for name, doc in OPTIMIZER_CASES.items():
        json.dump(doc, open(f"{out}/optimizer_states/{name}.json", "w"), indent=2)
    # R1: the saved before.json for a re-arm, plus the partial config the kit's set_optimizer sends (open question 1)
    before = OPTIMIZER_CASES["compaction_suspended"]["get_table_optimizer"]["TableOptimizer"]["configuration"]
    json.dump({"generated_at": iso(NOW), "note": "R1: after re-arm every field must equal this except 'enabled'. "
               "'kit_partial_update' is what pause_lib.sh set_optimizer sends today (roleArn + enabled only): "
               "if Glue replaces the whole configuration, minInputFiles/deleteFileThreshold/vpcConfiguration are lost.",
               "before": before, "kit_partial_update": {"roleArn": ROLE, "enabled": True},
               "unknown_future_field_case": dict(before, someFutureField={"keep": "me"})},
              open(f"{out}/optimizer_states/rearm_before.json", "w"), indent=2)

    for name, (expect, spec) in SNAPSHOT_CASES.items():
        json.dump({"generated_at": iso(NOW), "settle": "windows from the plan: Q2 = append in last 1h, no replace in last 6h",
                   "expected": expect, "snapshots_newest_first": snaps(spec)},
                  open(f"{out}/snapshot_logs/{name}.json", "w"), indent=2)

    print(f"{len(OPTIMIZER_CASES)} optimizer cases, {len(SNAPSHOT_CASES)} snapshot cases")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
