"""Level 1: each generated table gives its expected verdict and finding codes (the spec's expected-results table)."""
from __future__ import annotations

import pytest

from conftest import TEST_Q3_THRESHOLDS
from table_health.checks import check
from table_health.model import TableRef

QUICK_CODES = {"Q2", "Q3", "Q4", "Q5"}

# table -> (verdict, codes that must be present). D2 co-fires on most BLOCKED tables, so codes are a subset.
EXPECTED = {
    "healthy": ("HEALTHY", set()),
    "dup_separate_manifests": ("BLOCKED", {"D1"}),
    "dup_merged_manifest": ("BLOCKED", {"D1"}),
    "dup_inconsistent": ("BLOCKED", {"D1"}),
    "dup_over_cap": ("BLOCKED", {"D1"}),
    "settled_small_files": ("STALLED", {"D2"}),
    "type_mismatch_convertible": ("BLOCKED", {"F1"}),
    "type_mismatch_unconvertible": ("BLOCKED", {"F1"}),
    "case_collision_columns": ("BLOCKED", {"Q5"}),
    "rle_page_version_v2": ("WARN", {"Q4"}),
    "truncated_parquet": ("BLOCKED", {"F3"}),
    "duplicate_column_file": ("BLOCKED", {"F2"}),
    "poisoned_file_in_hour": ("BLOCKED", {"F1"}),
    "bloat_large_manifests": ("WARN", {"Q3"}),
    "bloat_large_metadata_json": ("WARN", {"Q3"}),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_verdict_and_codes(static_table, generated_at, name):
    report = check(static_table(name), TableRef("fed_logs_test", name), None, deep=True, now=generated_at,
                   thresholds=TEST_Q3_THRESHOLDS)
    verdict, codes = EXPECTED[name]
    assert report.verdict.name == verdict, [f.to_json() for f in report.findings]
    assert codes <= {f.code for f in report.findings}
    if verdict == "HEALTHY":
        assert report.findings == []


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_quick_codes(static_table, generated_at, name):
    report = check(static_table(name), TableRef("fed_logs_test", name), None, deep=False, now=generated_at,
                   thresholds=TEST_Q3_THRESHOLDS)
    want = EXPECTED[name][1] & QUICK_CODES
    assert {f.code for f in report.findings} & QUICK_CODES == want
