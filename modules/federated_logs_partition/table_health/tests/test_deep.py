from __future__ import annotations

import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pyiceberg.schema import Schema
from pyiceberg.types import LongType, NestedField, StringType

from table_health.checks import check
from table_health.checks.deep import (
    check_type,
    d1_duplicates,
    d2_settled,
    footer_candidates,
    footer_checks,
    group_hours,
)
from table_health.model import Certainty, TableRef, Verdict
from table_health.walk import walk


def deep_report(static_table, now, name, **kw):
    return check(static_table(name), TableRef("fed_logs_test", name), None, deep=True, now=now, **kw)


def test_d1_consistent_duplicates(static_table):
    f = d1_duplicates(walk(static_table("dup_separate_manifests")))
    assert f.code == "D1" and f.verdict is Verdict.BLOCKED and f.certainty is Certainty.CERTAIN
    assert f.detail["consistent"] is True and f.detail["extraRefs"] == 3
    assert f.rows == 3 * 150  # extra rows: rows counted twice


def test_d1_over_cap_percentage(static_table):
    f = d1_duplicates(walk(static_table("dup_over_cap")))
    assert f.detail["extraRefs"] == 4 and f.detail["extraRefPct"] == 16.7 and f.detail["consistent"] is True


def test_d1_inconsistent(static_table):
    f = d1_duplicates(walk(static_table("dup_inconsistent")))
    assert f.detail["consistent"] is False and f.detail["extraRefs"] == 1


def test_d1_none_on_healthy(static_table):
    assert d1_duplicates(walk(static_table("healthy"))) is None


def test_d2_counts_only_pcg_files_in_settled_hours(static_table, generated_at):
    table = static_table("settled_small_files")
    hours = group_hours(table, walk(table), generated_at)
    finding, flagged, buckets = d2_settled(hours)
    assert finding.code == "D2" and finding.verdict is Verdict.STALLED
    assert sorted(finding.detail["smallFilesByHour"].values()) == [14, 14, 14, 14]  # the 2 non-pcg files per hour are ignored
    assert len(flagged) == 4
    assert all(set(b) == {"<1MB", "1-10MB", "10-20MB", "20-32MB", ">=32MB"} for b in buckets.values())


def test_d2_quiet_on_healthy_and_recent_hours(static_table, generated_at):
    for name in ("healthy", "bloat_large_manifests"):
        table = static_table(name)
        assert d2_settled(group_hours(table, walk(table), generated_at))[0] is None


def test_check_type_allows_iceberg_promotions():
    assert check_type("long", "INT32", "NONE") == "promotion"
    assert check_type("double", "FLOAT", "NONE") == "promotion"
    assert check_type("long", "BYTE_ARRAY", "STRING") == "mismatch"
    assert check_type("string", "INT64", "NONE") == "mismatch"
    assert check_type("timestamptz", "INT64", "TIMESTAMP") == "ok"


def test_f1_poisoned_file_names_exactly_the_bad_file(static_table, expected, generated_at):
    report = deep_report(static_table, generated_at, "poisoned_file_in_hour")
    f1 = report.finding("F1")
    want = expected("poisoned_file_in_hour")["expected_findings"][0].split("name it: ")[1].rstrip(")")
    assert [os.path.basename(p) for p in f1.files] == [want]
    assert f1.rows == 100


def test_f1_convertible(static_table, generated_at):
    f1 = deep_report(static_table, generated_at, "type_mismatch_convertible").finding("F1")
    assert len(f1.files) == 3
    assert all(entry["convertible"] is True for entry in f1.detail["files"])
    assert f1.detail["files"][0]["columns"][0]["column"] == "status"


def test_f1_one_file_not_convertible(static_table, generated_at):
    f1 = deep_report(static_table, generated_at, "type_mismatch_unconvertible").finding("F1")
    assert sorted(entry["convertible"] for entry in f1.detail["files"]) == [False, True, True]


def test_f2_duplicate_column(static_table, generated_at):
    f2 = deep_report(static_table, generated_at, "duplicate_column_file").finding("F2")
    assert len(f2.files) == 1 and f2.certainty is Certainty.CERTAIN
    assert f2.detail["files"][0]["columns"] == ["status"]


def test_f3_truncated_file(static_table, generated_at):
    f3 = deep_report(static_table, generated_at, "truncated_parquet").finding("F3")
    assert len(f3.files) == 1
    reasons = f3.detail["files"][0]["reasons"]
    assert any(r.startswith("size") for r in reasons) and any(r.startswith("footer") for r in reasons)


def test_footer_cap_marks_coverage_partial(static_table, generated_at):
    table = static_table("type_mismatch_convertible")
    w = walk(table)
    hours = group_hours(table, w, generated_at)
    _, flagged, _ = d2_settled(hours)
    candidates = footer_candidates(hours, flagged, all_settled=False)
    findings, coverage = footer_checks(table, candidates, max_reads=5)
    assert coverage == {"coverage": "partial", "footerReads": 5, "footerCandidates": 40, "footerErrors": 0}


def test_deep_block_in_report(static_table, generated_at):
    report = deep_report(static_table, generated_at, "truncated_parquet")
    assert report.deep["coverage"] == "complete"
    assert report.deep["liveReferences"] == 40
    assert report.deep["footerCandidates"] == 40
    assert report.numbers["extraRefs"] == 0


def test_deep_runs_when_a_quick_check_flags(static_table, generated_at):
    report = check(static_table("case_collision_columns"), TableRef("d", "t"), None, deep=False, now=generated_at)
    assert report.deep is not None
    report = check(static_table("healthy"), TableRef("d", "t"), None, deep=False, now=generated_at)
    assert report.deep is None


def test_unpartitioned_table_skips_d2(tmp_path, generated_at):
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("u", uri=f"sqlite:///{tmp_path}/c.db", warehouse=f"file://{tmp_path}/w")
    catalog.create_namespace("db")
    schema = Schema(NestedField(1, "id", LongType(), required=False), NestedField(2, "msg", StringType(), required=False))
    table = catalog.create_table("db.flat", schema=schema)
    # pyiceberg 0.10.0 can't write Parquet with pyarrow 14 (the Glue pins), so write the file with pyarrow.
    path = tmp_path / "pcg-flat.parquet"
    pq.write_table(pa.table({"id": pa.array([1, 2], pa.int64()), "msg": pa.array(["a", "b"])}), str(path))
    table.add_files(["file://" + str(path)])
    report = check(table, TableRef("db", "flat"), None, deep=True, now=generated_at)
    assert report.verdict is Verdict.HEALTHY
    assert report.deep["untimedReferences"] == 1


@pytest.mark.parametrize("name", ["healthy", "rle_page_version_v2"])
def test_footer_reads_nothing_without_flagged_hours(static_table, generated_at, name):
    report = deep_report(static_table, generated_at, name)
    assert report.deep["footerCandidates"] == 0 and report.deep["coverage"] == "complete"
