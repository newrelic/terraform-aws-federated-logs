"""Level 3: dedupe invariants I1 to I5, refusals, and the commit race."""
from __future__ import annotations

import io
import json

import pytest

from conftest import NAMESPACE, append_parquet, data_listing
from table_health import config
from table_health.cli import main
from table_health.fixes.dedupe import dedupe
from table_health.model import Refused, TableRef
from table_health.sinks.file import ReportStore
from table_health.walk import walk

RUN = "2026-11-27T09-17-03Z-a1b2"


def ref(name):
    return TableRef(NAMESPACE, name)


def run_dedupe(table, name, tmp_path, now, **kw):
    out = io.StringIO()
    kw.setdefault("apply", True)
    result = dedupe(table, ref(name), None, ReportStore(str(tmp_path / "reports")), now=now, run_id=RUN, out=out,
                    sleep=lambda s: None, **kw)
    return result, out.getvalue()


@pytest.mark.parametrize("name", ["dup_separate_manifests", "dup_merged_manifest"])
def test_dedupe_leaves_one_reference_per_file(writable_table, tables_root, tmp_path, generated_at, name):
    table = writable_table(name)
    before = walk(table)
    listing = data_listing(tables_root, name)
    result, out = run_dedupe(table, name, tmp_path, generated_at)
    after = walk(table.refresh())
    assert after.duplicates == {}
    assert after.paths == before.paths  # I2
    assert after.live_rows == before.live_rows - result.plan.extra_rows  # I3
    assert data_listing(tables_root, name) == listing  # I4: no data file written, moved or deleted
    summary = table.current_snapshot().summary
    assert summary[config.PROP_RUN_ID] == RUN and summary[config.PROP_ACTION] == "dedupe"  # I5
    assert summary[config.PROP_FILES] == str(len(result.plan.files))
    assert summary[config.PROP_ROWS] == str(result.plan.extra_rows)
    assert result.failed == []
    assert "stop counting" in out


def test_dry_run_writes_nothing_to_the_table(writable_table, tmp_path, generated_at):
    table = writable_table("dup_separate_manifests")
    location = table.metadata_location
    result, out = run_dedupe(table, "dup_separate_manifests", tmp_path, generated_at, apply=False)
    assert table.refresh().metadata_location == location
    assert result.committed is None
    assert "dry run" in out and "3 extra references" in out
    plan = json.loads((tmp_path / "reports" / "plans" / f"{NAMESPACE}.dup_separate_manifests.dedupe.json").read_text())
    assert plan["extraRefs"] == 3 and len(plan["files"]) == 2


def test_inconsistent_duplicates_refuse(writable_table, tmp_path, generated_at):
    with pytest.raises(Refused) as e:
        run_dedupe(writable_table("dup_inconsistent"), "dup_inconsistent", tmp_path, generated_at)
    assert e.value.rule == "duplicates disagree on row count, size or partition"


def test_over_cap_refuses(writable_table, tmp_path, generated_at):
    with pytest.raises(Refused) as e:
        run_dedupe(writable_table("dup_over_cap"), "dup_over_cap", tmp_path, generated_at)
    assert e.value.rule == "extra references are 16.7% of live references (limit 10%)"


def test_no_duplicates_is_a_clean_no_op(writable_table, tmp_path, generated_at):
    table = writable_table("healthy")
    location = table.metadata_location
    result, out = run_dedupe(table, "healthy", tmp_path, generated_at)
    assert result.committed is None and "nothing to dedupe" in out
    assert table.refresh().metadata_location == location


def test_commit_race_rebuilds_and_retries(writable_table, tmp_path, generated_at):
    name = "dup_separate_manifests"
    table = writable_table(name)
    before = walk(table)
    racer = {}

    def hook():  # another writer commits one new file between our plan and our commit
        other = writable_table.catalog.load_table(f"{NAMESPACE}.{name}")
        hour = int(generated_at.timestamp() // 3600) - 28
        racer["path"] = append_parquet(other, tmp_path / "pcg-racer000001.parquet", 3, hour)

    result, out = run_dedupe(table, name, tmp_path, generated_at, before_commit=hook)
    assert result.attempts == 2 and "another writer committed first" in out
    after = walk(table.refresh())
    assert after.duplicates == {}
    assert racer["path"] in after.paths
    assert after.live_rows == before.live_rows - result.plan.extra_rows + 3
    assert result.failed == []


def test_cli_dedupe_dry_run_apply_and_refusal(writable_table, tmp_path, capsys):
    writable_table("dup_separate_manifests")
    writable_table("dup_over_cap")
    env = {"PYICEBERG_DEFAULT_CATALOG": "fix", "PYICEBERG_CATALOG__FIX__TYPE": "sql",
           "PYICEBERG_CATALOG__FIX__URI": f"sqlite:///{tmp_path}/catalog.db",
           "TABLE_HEALTH_REPORT_DIR": str(tmp_path / "out")}
    assert main(["fix", "dedupe", f"{NAMESPACE}.dup_separate_manifests"], env) == 0
    assert "dry run" in capsys.readouterr().out
    assert main(["fix", "dedupe", f"{NAMESPACE}.dup_separate_manifests", "--apply"], env) == 0
    assert "verified" in capsys.readouterr().out
    assert main(["fix", "dedupe", f"{NAMESPACE}.dup_over_cap", "--apply"], env) == 2
    assert capsys.readouterr().out.strip().splitlines()[-1].startswith("refused: extra references are 16.7%")
