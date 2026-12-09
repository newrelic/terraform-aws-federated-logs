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
FIX_COMMIT_DEADLINE_SECONDS = 1800  # no new commit attempt after this long (quarantine holds the optimizer off)
QUARANTINE_MAX_FILES = 1000
QUARANTINE_MAX_ROW_PCT_24H = 1
CORRUPTED_EXTRA_RETENTION_DAYS = 7

# Provisional until PR 13 calibrates them on real tables. A None value turns that Q3 threshold off.
# Healthy tables measured 1.2 to 4 MB of metadata.json, 238 manifests and 1.59 GB of manifests;
# compaction failed on memory limits at 2,057 manifests and about 15 GB.
Q3_METADATA_JSON_BYTES: Optional[int] = 10_000_000
Q3_MANIFEST_COUNT: Optional[int] = 650
Q3_MANIFEST_TOTAL_BYTES: Optional[int] = 5_000_000_000
Q3_SNAPSHOT_COUNT: Optional[int] = 5_000

WRITER_PREFIX = "pcg-"

PROP_RUN_ID = "nr.table-health.run-id"
PROP_ACTION = "nr.table-health.action"
PROP_FILES = "nr.table-health.files"
PROP_ROWS = "nr.table-health.rows"
