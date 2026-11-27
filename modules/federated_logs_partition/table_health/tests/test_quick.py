from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from pyiceberg.schema import Schema
from pyiceberg.types import ListType, LongType, NestedField, StringType, StructType

from conftest import FIXTURES, TEST_Q3_THRESHOLDS
from table_health.checks import check
from table_health.checks.quick import (
    SnapshotInfo,
    flatten_field_paths,
    q2_progress,
    q3_size,
    q4_properties,
    q5_case_collisions,
)
from table_health.model import Certainty, TableRef, Verdict

NO_THRESHOLDS = dict.fromkeys(TEST_Q3_THRESHOLDS)


def load_snapshot_case(name):
    doc = json.loads((FIXTURES / "snapshot_logs" / f"{name}.json").read_text())
    snaps = [SnapshotInfo(s["snapshot_id"], datetime.fromisoformat(s["timestamp"]), s["operation"], {})
             for s in doc["snapshots_newest_first"]]
    return snaps, datetime.fromisoformat(doc["generated_at"]), doc["expected"]


@pytest.mark.parametrize("name", ["q2_healthy", "q2_stalled", "q2_no_recent_append", "q2_short_history",
                                  "q2_boundary_just_inside", "q2_boundary_just_outside"])
def test_q2_snapshot_logs(name):
    snaps, now, expected = load_snapshot_case(name)
    finding, note = q2_progress(snaps, now)
    if expected["flag"]:
        assert finding is not None and finding.code == "Q2" and finding.verdict is Verdict.STALLED
    else:
        assert finding is None
    if "report" in expected:
        assert note == expected["report"]


def test_q2_long_history_without_replace_says_so():
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    snaps = [SnapshotInfo(i, now - timedelta(hours=h), "append", {}) for i, h in enumerate([0.1, 3, 7, 9])]
    finding, _ = q2_progress(snaps, now)
    assert finding is not None and finding.verdict is Verdict.STALLED
    assert "no replace in retained history (9 hours)" in finding.summary


def test_q2_no_snapshots_raises_nothing():
    assert q2_progress([], datetime(2026, 11, 27, tzinfo=timezone.utc))[0] is None


def test_q4_on_rle_table(static_table):
    finding = q4_properties(static_table("rle_page_version_v2"))
    assert finding.code == "Q4" and finding.verdict is Verdict.WARN and finding.certainty is Certainty.SUSPECTED
    assert "write.parquet.page-version" in finding.summary
    assert q4_properties(static_table("healthy")) is None


def test_q5_on_case_collision_table(static_table):
    finding = q5_case_collisions(static_table("case_collision_columns").schema())
    assert finding.code == "Q5" and finding.verdict is Verdict.BLOCKED and finding.certainty is Certainty.CERTAIN
    assert finding.detail["collisions"] == [["Host", "host"]]
    assert q5_case_collisions(static_table("healthy").schema()) is None


def test_q5_counts_nested_fields():
    schema = Schema(
        NestedField(1, "message", StructType(NestedField(2, "UID", StringType()), NestedField(3, "uid", StringType()))),
        NestedField(4, "tags", ListType(5, StructType(NestedField(6, "K", LongType()), NestedField(7, "k", LongType())))),
    )
    assert "tags.element.K" in flatten_field_paths(schema)
    finding = q5_case_collisions(schema)
    assert finding.detail["collisions"] == [["message.UID", "message.uid"], ["tags.element.K", "tags.element.k"]]


@pytest.mark.parametrize("name", ["bloat_large_manifests", "bloat_large_metadata_json"])
def test_q3_numbers_match_the_generator(static_table, expected, generated_at, name):
    facts = expected(name)
    _, sizes = q3_size(static_table(name), now=generated_at, **NO_THRESHOLDS)
    assert sizes["metadataBytes"] == facts["metadata_json_bytes"]
    assert sizes["manifestCount"] == facts["manifest_count"]
    assert sizes["manifestBytes"] == facts["manifest_bytes_total"]
    assert sizes["manifestLargestBytes"] == facts["manifest_bytes_largest"]
    assert sizes["snapshotCount"] == facts["snapshots"]
    assert sizes["metadataLogLength"] == facts["metadata_log_entries"]


@pytest.mark.parametrize("name", ["bloat_large_manifests", "bloat_large_metadata_json"])
def test_q3_raises_nothing_without_thresholds_and_warns_with_them(static_table, generated_at, name):
    assert q3_size(static_table(name), now=generated_at, **NO_THRESHOLDS)[0] is None
    finding, _ = q3_size(static_table(name), now=generated_at, **TEST_Q3_THRESHOLDS)
    assert finding.code == "Q3" and finding.verdict is Verdict.WARN


def test_q3_default_thresholds_stay_quiet_on_test_tables(static_table, generated_at):
    for name in ("bloat_large_manifests", "bloat_large_metadata_json", "healthy"):
        assert q3_size(static_table(name), now=generated_at)[0] is None


def test_check_on_empty_table_is_healthy(tmp_path, generated_at):
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("empty", uri=f"sqlite:///{tmp_path}/c.db", warehouse=f"file://{tmp_path}/w")
    catalog.create_namespace("db")
    table = catalog.create_table("db.empty", schema=Schema(NestedField(1, "id", LongType(), required=False)))
    report = check(table, TableRef("db", "empty"), None, deep=True, now=generated_at)
    assert report.verdict is Verdict.HEALTHY
    assert report.findings == []
    assert report.numbers["manifestCount"] == 0 and report.numbers["snapshotCount"] == 0
