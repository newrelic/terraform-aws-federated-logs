from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
FIXTURES = TESTS / "fixtures"
PACKAGE_ROOT = TESTS.parent
NAMESPACE = "fed_logs_test"

# Provisional Q3 thresholds that the two bloat tables cross and every other test table stays under.
TEST_Q3_THRESHOLDS = {
    "metadata_json_bytes": 500_000,
    "manifest_count": 400,
    "manifest_total_bytes": 5_000_000,
    "snapshot_count": 400,
}


def tables_dir() -> Path:
    raw = os.environ.get("TABLE_HEALTH_TABLES") or str(PACKAGE_ROOT / ".generated" / "tables")
    path = Path(raw)
    if not (path / "catalog.db").exists():
        pytest.fail(
            f"no generated tables at {path}. Build them with: "
            f"python -I tests/data/make_test_tables.py {path} (pyiceberg 0.12.0), "
            "or set TABLE_HEALTH_TABLES",
            pytrace=False,
        )
    return path


@pytest.fixture(scope="session")
def tables_root() -> Path:
    return tables_dir()


@pytest.fixture(scope="session")
def generated_at(tables_root: Path) -> datetime:
    """The clock the generator used. Hours in the tables are relative to it."""
    index = json.loads((tables_root / "expected" / "_index.json").read_text())
    return datetime.fromisoformat(index["generated_at"]) + timedelta(minutes=5)


@pytest.fixture(scope="session")
def expected(tables_root: Path):
    def load(name: str) -> dict:
        return json.loads((tables_root / "expected" / f"{name}.json").read_text())

    return load


def metadata_location(root: Path, name: str) -> str:
    con = sqlite3.connect(str(root / "catalog.db"))
    try:
        row = con.execute(
            "select metadata_location from iceberg_tables where table_namespace=? and table_name=?",
            (NAMESPACE, name),
        ).fetchone()
    finally:
        con.close()
    assert row, f"table {name} not in catalog"
    return row[0]


@pytest.fixture(scope="session")
def static_table(tables_root: Path):
    """Read-only handle on a generated table, as the spec asks (StaticTable.from_metadata)."""
    from pyiceberg.table import StaticTable

    def load(name: str):
        return StaticTable.from_metadata(metadata_location(tables_root, name))

    return load


@pytest.fixture
def writable_table(tables_root: Path, tmp_path: Path):
    """A generated table registered in a fresh SQL catalog, for fixes that commit.

    Commits only add metadata files next to the originals, and the shared catalog.db keeps pointing at
    the original metadata, so every other test still sees the table as generated.
    """
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("fix", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}/warehouse")
    catalog.create_namespace(NAMESPACE)

    def make(name: str):
        return catalog.register_table(f"{NAMESPACE}.{name}", metadata_location(tables_root, name))

    make.catalog = catalog
    return make


def data_listing(tables_root: Path, name: str) -> dict:
    """path -> (size, mtime) for every data file the generator wrote for a table."""
    out = {}
    for p in sorted((tables_root / "data_files" / name).iterdir()):
        st = p.stat()
        out[str(p)] = (st.st_size, st.st_mtime_ns)
    return out


def append_parquet(table, path, rows: int, hour_value: int, props=None):
    """Write `rows` rows into one hour and fast-append the file, without pyiceberg's Parquet code.

    pyiceberg 0.10's writer and add_files need pyarrow features that 14.0.2 (the Glue pin) lacks.
    """
    from datetime import datetime, timedelta, timezone

    import pyarrow as pa
    import pyarrow.parquet as pq
    from pyiceberg.manifest import DataFile, DataFileContent, FileFormat
    from pyiceberg.typedef import Record

    start = datetime.fromtimestamp(hour_value * 3600, timezone.utc)
    pq.write_table(pa.table({
        "id": pa.array(range(rows), pa.int64()),
        "ts": pa.array([start + timedelta(seconds=i) for i in range(rows)], pa.timestamp("us", tz="UTC")),
        "level": pa.array(["INFO"] * rows), "message": pa.array(["x"] * rows),
        "status": pa.array([200] * rows, pa.int64()),
    }), str(path))
    df = DataFile.from_args(content=DataFileContent.DATA, file_path="file://" + str(path),
                            file_format=FileFormat.PARQUET, partition=Record(hour_value), record_count=rows,
                            file_size_in_bytes=os.path.getsize(path))
    with table.transaction() as tx:
        with tx.update_snapshot(snapshot_properties=props or {}).fast_append() as fa:
            fa.append_data_file(df)
    return "file://" + str(path)


class FakeEngine:
    """An in-memory managed compactor: stores the configuration it is sent and returns it on read."""

    catalog_id = "111122223333"

    def __init__(self, runs=(), *, enabled=True, readable=True):
        import copy

        self._copy = copy.deepcopy
        self.configuration = {"roleArn": "arn:aws:iam::111122223333:role/opt", "enabled": enabled,
                              "compactionConfiguration": {"icebergConfiguration": {"strategy": "binpack"}}}
        self.runs = list(runs)
        self.readable = readable
        self.sent = []

    def get_state(self, ref):
        from table_health.model import OptimizerState

        return OptimizerState(enabled=self.configuration["enabled"], configuration=self._copy(self.configuration),
                              runs=list(self.runs))

    def set_configuration(self, ref, configuration):
        self.sent.append(self._copy(configuration))
        self.configuration = self._copy(configuration)

    def can_read_table_location(self, ref):
        return self.readable


def failing_runs(now, error, hours=(1, 2)):
    from datetime import timedelta

    from table_health.model import OptimizerRun

    return [OptimizerRun(now - timedelta(hours=h), now - timedelta(hours=h) + timedelta(minutes=10), "failed", error)
            for h in hours]
