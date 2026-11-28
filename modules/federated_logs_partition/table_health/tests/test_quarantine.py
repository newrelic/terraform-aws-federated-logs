"""Level 3c: quarantine and restore, invariants X1 to X4, limits and refusals."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from conftest import NAMESPACE, FakeEngine, append_parquet, data_listing, failing_runs
from table_health import config
from table_health.fixes.quarantine import quarantine
from table_health.fixes.restore import restore
from table_health.model import InvariantFailed, Refused, TableRef
from table_health.sinks.file import ReportStore
from table_health.walk import walk

RUN = "2026-11-27T10-00-00Z-beef"
LOOSE = {"max_row_pct": 5}  # the test tables are small: one bad file is 2.5% of their rows


def sha256(path: str) -> str:
    return hashlib.sha256(Path(path.replace("file://", "")).read_bytes()).hexdigest()


def run_quarantine(table, name, tmp_path, now, engine, *, apply=True, max_rows=1_000_000, **kw):
    out = io.StringIO()
    kw = dict(LOOSE, **kw)
    result = quarantine(table, TableRef(NAMESPACE, name), engine, ReportStore(str(tmp_path / "reports")),
                        apply=apply, max_rows=max_rows if apply else None, now=now, run_id=RUN,
                        corrupted_root="file://" + str(tmp_path / "corrupted"), out=out, sleep=lambda s: None, **kw)
    return result, out.getvalue()


def engine_for(name, now):
    error = {"poisoned_file_in_hour": "Unsupported type: long", "truncated_parquet": "S3 Access Denied Error"}[name]
    return FakeEngine(failing_runs(now, error))


@pytest.mark.parametrize("name,code", [("poisoned_file_in_hour", "F1"), ("truncated_parquet", "F3")])
def test_quarantine_removes_exactly_the_bad_file(writable_table, tables_root, tmp_path, generated_at, name, code):
    table = writable_table(name)
    engine = engine_for(name, generated_at)
    before = walk(table)
    listing = data_listing(tables_root, name)
    result, out = run_quarantine(table, name, tmp_path, generated_at, engine)

    (bad,) = result.plan.files
    after = walk(table.refresh())
    assert after.paths == before.paths - {bad.path}  # X2: only the planned file left the table
    assert len(after.refs) == len(before.refs) - 1
    assert after.live_rows == before.live_rows - bad.rows
    assert data_listing(tables_root, name) == listing  # the original object stays in place

    audit = json.loads((tmp_path / "corrupted" / name / RUN / "audit.json").read_text())
    entry = audit["files"][0]
    assert audit["runId"] == RUN and audit["table"] == f"{NAMESPACE}.{name}"
    assert audit["snapshotIdBefore"] == before.snapshot_id and audit["snapshotIdAfter"] == result.committed
    assert entry["path"] == bad.path and entry["reason"] == code and entry["rows"] == bad.rows
    assert entry["checksum"] == sha256(bad.path) == sha256(entry["copyPath"])  # X1
    assert entry["size"] == os.path.getsize(entry["copyPath"].replace("file://", ""))

    summary = table.current_snapshot().summary
    assert summary.operation.value == "delete"
    assert summary[config.PROP_ACTION] == "quarantine" and summary[config.PROP_ROWS] == str(bad.rows)
    assert [c["enabled"] for c in engine.sent] == [False, True]  # disabled for the copy and commit, then enabled
    assert result.failed == []
    if name == "poisoned_file_in_hour":
        assert len(after.refs) == 39


def test_crash_between_copy_and_commit_leaves_the_audit_record(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table = writable_table(name)
    engine = engine_for(name, generated_at)
    location = table.metadata_location
    with pytest.raises(InvariantFailed):
        run_quarantine(table, name, tmp_path, generated_at, engine, crash_after_copy=True)
    assert table.refresh().metadata_location == location  # nothing committed, nothing hidden
    assert (tmp_path / "corrupted" / name / RUN / "audit.json").exists()
    assert engine.configuration["enabled"] is True


def test_dry_run_writes_nothing(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table = writable_table(name)
    engine = engine_for(name, generated_at)
    location = table.metadata_location
    result, out = run_quarantine(table, name, tmp_path, generated_at, engine, apply=False)
    assert table.refresh().metadata_location == location and engine.sent == []
    assert not (tmp_path / "corrupted").exists()
    assert "dry run" in out and "100 rows" in out and "2.50% of live rows" in out


def test_refuses_more_files_than_the_limit(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    with pytest.raises(Refused) as e:
        run_quarantine(writable_table(name), name, tmp_path, generated_at, engine_for(name, generated_at), max_files=0)
    assert e.value.rule == "the plan has 1 files (limit 0 per run)"


def test_refuses_over_the_row_share_at_the_default_limit(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    with pytest.raises(Refused) as e:
        run_quarantine(writable_table(name), name, tmp_path, generated_at, engine_for(name, generated_at),
                       max_row_pct=config.QUARANTINE_MAX_ROW_PCT_24H)
    assert e.value.rule == "quarantined rows in 24 hours would be 2.50% of live rows (limit 1%)"


def test_row_share_counts_earlier_quarantines_in_24_hours(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table = writable_table(name)
    hour = int(generated_at.timestamp() // 3600) - 2
    append_parquet(table, tmp_path / "pcg-earlier000001.parquet", 3, hour,
                   props={config.PROP_ACTION: "quarantine", config.PROP_ROWS: "150", config.PROP_RUN_ID: "earlier"})
    with pytest.raises(Refused) as e:
        run_quarantine(table, name, tmp_path, generated_at, engine_for(name, generated_at))
    assert e.value.rule.startswith("quarantined rows in 24 hours would be 6.25% of live rows")


def test_refuses_when_max_rows_is_smaller_than_the_plan(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    with pytest.raises(Refused) as e:
        run_quarantine(writable_table(name), name, tmp_path, generated_at, engine_for(name, generated_at), max_rows=99)
    assert e.value.rule == "--max-rows 99 is smaller than the 100 rows this plan hides"


def test_gate_refuses_unexplained_and_no_engine(writable_table, tmp_path, generated_at):
    name = "truncated_parquet"
    engine = FakeEngine(failing_runs(generated_at, "Invalid REPLACE operation: 1 > 0") +
                        failing_runs(generated_at, "S3 Access Denied Error", hours=(3,)))
    table = writable_table(name)
    with pytest.raises(Refused) as e:
        run_quarantine(table, name, tmp_path, generated_at, engine)
    assert e.value.rule == "cause is UNEXPLAINED: quarantine needs FILE or BOTH"
    with pytest.raises(Refused) as e:
        run_quarantine(table, name, tmp_path, generated_at, None)
    assert e.value.rule == "cause is NONE: quarantine needs FILE or BOTH"


def test_refuses_while_a_run_is_in_progress(writable_table, tmp_path, generated_at):
    from datetime import timedelta

    from table_health.model import OptimizerRun

    name = "poisoned_file_in_hour"
    engine = engine_for(name, generated_at)
    engine.runs.insert(0, OptimizerRun(generated_at - timedelta(minutes=3), None, "in_progress"))
    with pytest.raises(Refused) as e:
        run_quarantine(writable_table(name), name, tmp_path, generated_at, engine)
    assert e.value.rule == "a compaction run is in progress"


# --- restore ---------------------------------------------------------------------------------


def _quarantined(writable_table, tmp_path, now, name="poisoned_file_in_hour"):
    table = writable_table(name)
    result, _ = run_quarantine(table, name, tmp_path, now, engine_for(name, now))
    entry = json.loads((tmp_path / "corrupted" / name / RUN / "audit.json").read_text())["files"][0]
    return table.refresh(), entry


def run_restore(table, name, copy_path, tmp_path, now, apply=True):
    out = io.StringIO()
    result = restore(table, TableRef(NAMESPACE, name), copy_path, ReportStore(str(tmp_path / "reports")),
                     apply=apply, now=now, run_id="2026-11-27T11-00-00Z-cafe", out=out, sleep=lambda s: None)
    return result, out.getvalue()


def test_restore_adds_the_file_back(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table, entry = _quarantined(writable_table, tmp_path, generated_at)
    before = walk(table)
    result, out = run_restore(table, name, entry["copyPath"], tmp_path, generated_at)
    after = walk(table.refresh())
    assert [r.file_path for r in after.refs].count(entry["path"]) == 1  # X4
    assert after.live_rows == before.live_rows + entry["rows"]
    summary = table.current_snapshot().summary
    assert summary.operation.value == "append" and summary[config.PROP_ACTION] == "restore"
    assert result.copied_back is False  # the original object was still in place


def test_restore_refuses_a_tampered_copy(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table, entry = _quarantined(writable_table, tmp_path, generated_at)
    with open(entry["copyPath"].replace("file://", ""), "ab") as f:
        f.write(b"tampered")
    with pytest.raises(Refused) as e:
        run_restore(table, name, entry["copyPath"], tmp_path, generated_at)
    assert e.value.rule == "the copy doesn't match its audit record (size or checksum)"


def test_restore_refuses_without_an_audit_record(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table, entry = _quarantined(writable_table, tmp_path, generated_at)
    os.remove(str(Path(entry["copyPath"].replace("file://", "")).parent / "audit.json"))
    with pytest.raises(Refused) as e:
        run_restore(table, name, entry["copyPath"], tmp_path, generated_at)
    assert e.value.rule.startswith("no audit record next to")


def test_restore_refuses_a_file_that_is_still_live(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table, entry = _quarantined(writable_table, tmp_path, generated_at)
    run_restore(table, name, entry["copyPath"], tmp_path, generated_at)
    with pytest.raises(Refused) as e:
        run_restore(table.refresh(), name, entry["copyPath"], tmp_path, generated_at)
    assert e.value.rule == "the file is already live in the table"


def test_restore_copies_the_file_back_when_the_original_is_gone(tmp_path, generated_at):
    """On a private table, so deleting the original object can't affect the shared test data."""
    from pyiceberg.catalog.sql import SqlCatalog
    from pyiceberg.partitioning import PartitionField, PartitionSpec
    from pyiceberg.schema import Schema
    from pyiceberg.transforms import HourTransform
    from pyiceberg.types import LongType, NestedField, StringType, TimestamptzType

    import pyarrow as pa
    import pyarrow.parquet as pq

    catalog = SqlCatalog("own", uri=f"sqlite:///{tmp_path}/own.db", warehouse=f"file://{tmp_path}/w")
    catalog.create_namespace(NAMESPACE)
    schema = Schema(NestedField(1, "id", LongType(), required=False), NestedField(2, "ts", TimestamptzType(), required=False),
                    NestedField(3, "level", StringType(), required=False), NestedField(4, "message", StringType(), required=False),
                    NestedField(5, "status", LongType(), required=False))
    spec = PartitionSpec(PartitionField(source_id=2, field_id=1000, transform=HourTransform(), name="ts_hour"))
    table = catalog.create_table(f"{NAMESPACE}.own", schema=schema, partition_spec=spec)
    hour = int(generated_at.timestamp() // 3600) - 30
    data = tmp_path / "data"
    data.mkdir()
    for i in range(10):
        append_parquet(table, data / f"pcg-own{i:08d}.parquet", 5, hour)
    bad = data / "pcg-own00000003.parquet"
    t = pq.read_table(str(bad))
    pq.write_table(t.set_column(4, "status", pa.array([str(v) for v in t["status"].to_pylist()])), str(bad))
    size = os.path.getsize(bad)
    # The manifest must agree on the new size, or F3 (size mismatch) fires instead of F1.
    table = _rewrite_size(table, "file://" + str(bad), size)

    engine = FakeEngine(failing_runs(generated_at, "Unsupported type: long"))
    out = io.StringIO()
    quarantine(table, TableRef(NAMESPACE, "own"), engine, ReportStore(str(tmp_path / "r")), apply=True, max_rows=100,
               now=generated_at, run_id=RUN, corrupted_root="file://" + str(tmp_path / "corrupted"), out=out,
               max_row_pct=20, sleep=lambda s: None)
    entry = json.loads((tmp_path / "corrupted" / "own" / RUN / "audit.json").read_text())["files"][0]
    os.remove(bad)  # orphan-file cleanup deleted the original
    result, _ = run_restore(table.refresh(), "own", entry["copyPath"], tmp_path, generated_at)
    assert result.copied_back is True and sha256(str(bad)) == entry["checksum"]
    assert "file://" + str(bad) in walk(table.refresh()).paths


def _rewrite_size(table, path, size):
    from pyiceberg.manifest import DataFile, DataFileContent, FileFormat

    w = walk(table, keep={path})
    old = w.data_files[path]
    new = DataFile.from_args(content=DataFileContent.DATA, file_path=path, file_format=FileFormat.PARQUET,
                             partition=old.partition, record_count=old.record_count, file_size_in_bytes=size)
    with table.transaction() as tx:
        with tx.update_snapshot().overwrite() as ow:
            ow.delete_data_file(old)
            ow.append_data_file(new)
    return table.refresh()


def test_cli_quarantine_without_an_engine_refuses(writable_table, tmp_path, capsys):
    from table_health.cli import main

    writable_table("poisoned_file_in_hour")
    env = {"PYICEBERG_DEFAULT_CATALOG": "fix", "PYICEBERG_CATALOG__FIX__TYPE": "sql",
           "PYICEBERG_CATALOG__FIX__URI": f"sqlite:///{tmp_path}/catalog.db",
           "TABLE_HEALTH_REPORT_DIR": str(tmp_path / "out")}
    assert main(["fix", "quarantine", f"{NAMESPACE}.poisoned_file_in_hour", "--apply", "--max-rows", "100"], env) == 2
    assert "refused: cause is NONE: quarantine needs FILE or BOTH" in capsys.readouterr().out


def test_x2_checks_the_files_that_left_even_when_others_appended():
    from table_health.fixes.quarantine import quarantine_invariants
    from table_health.walk import LiveRef, Walk

    def w(*paths):
        return Walk(refs=[LiveRef(p, 10, 100, (1,), 0) for p in paths])

    before, after = w("a", "b", "c"), w("b", "new")  # "c" left too, beside the planned "a"
    failed = quarantine_invariants(before, after, ["a"], plan_rows=10, audited_rows=10, others_rows=10,
                                   others_ops={"append"}, within_limits=True)
    assert any("not exactly the planned ones" in f for f in failed)
    ok = quarantine_invariants(before, w("b", "c", "new"), ["a"], plan_rows=10, audited_rows=10, others_rows=10,
                               others_ops={"append"}, within_limits=True)
    assert ok == []


def test_quarantine_survives_a_racing_append(writable_table, tmp_path, generated_at):
    name = "poisoned_file_in_hour"
    table = writable_table(name)
    before = walk(table)

    def hook():
        other = writable_table.catalog.load_table(f"{NAMESPACE}.{name}")
        append_parquet(other, tmp_path / "pcg-racer000003.parquet", 3, int(generated_at.timestamp() // 3600) - 2)

    result, out = run_quarantine(table, name, tmp_path, generated_at, engine_for(name, generated_at),
                                 before_commit=hook)
    assert result.failed == [] and "another writer committed first" in out
    after = walk(table.refresh())
    assert after.live_rows == before.live_rows - result.plan.rows + 3
