"""Every constant from the spec. Tests override them by passing keyword arguments, never through the CLI."""
from __future__ import annotations

from typing import Optional

SETTLE_WINDOW_HOURS = 24
SMALL_FILE_BYTES = 1_048_576
D2_MIN_SMALL_FILES = 10
Q1_WARN_FAILURES = 2
Q1_BLOCK_FAILURES = 4
Q1_STALL_HOURS = 3
Q2_APPEND_WINDOW_HOURS = 1
Q2_REPLACE_WINDOW_HOURS = 6
OPTIMIZER_RUN_HISTORY = 20
MAX_FOOTER_READS = 2_000
DEDUPE_MAX_EXTRA_PCT = 10
COMMIT_RETRIES = 5
COMMIT_MAX_WAIT_SECONDS = 30
QUARANTINE_MAX_FILES = 10
QUARANTINE_MAX_ROW_PCT_24H = 1
CORRUPTED_EXTRA_RETENTION_DAYS = 7

# None until real tables set them (PR 13). While None, Q3 reports its numbers and raises no finding.
Q3_METADATA_JSON_BYTES: Optional[int] = None
Q3_MANIFEST_COUNT: Optional[int] = None
Q3_MANIFEST_TOTAL_BYTES: Optional[int] = None
Q3_SNAPSHOT_COUNT: Optional[int] = None

WRITER_PREFIX = "pcg-"

PROP_RUN_ID = "nr.table-health.run-id"
PROP_ACTION = "nr.table-health.action"
PROP_FILES = "nr.table-health.files"
PROP_ROWS = "nr.table-health.rows"
