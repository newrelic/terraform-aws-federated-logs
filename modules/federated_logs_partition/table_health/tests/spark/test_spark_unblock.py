"""Level 4: Spark's rewrite_data_files fails on each broken table before our fix and succeeds after it.

Spark 3.5 with Iceberg reads the same SQLite catalog that pyiceberg writes. Needs Java 17 and pyspark 3.5.
"""
from __future__ import annotations

import io
import os

import pytest

from conftest import NAMESPACE, FakeEngine, failing_runs
from table_health.fixes.dedupe import dedupe
from table_health.fixes.quarantine import quarantine
from table_health.model import TableRef
from table_health.sinks.file import ReportStore
from table_health.walk import walk

pytestmark = pytest.mark.spark

# The first Iceberg release whose rewrite validates added against replaced records, the check behind Glue's
# "Invalid REPLACE operation". 1.5.2 to 1.8.1 compact duplicate references without failing.
ICEBERG_VERSION = "1.9.2"
CATALOG = "lvl4"

if os.environ.get("TABLE_HEALTH_SPARK") != "1":
    pytest.skip("Spark tests need TABLE_HEALTH_SPARK=1, Java 17 and pyspark 3.5", allow_module_level=True)


@pytest.fixture(scope="session")
def spark(tmp_path_factory):
    from pyspark.sql import SparkSession

    # Spark keeps its own catalog and registers each metadata file it tests. Sharing pyiceberg's SQLite file
    # doesn't work: Iceberg's pooled JDBC connection holds an old read snapshot of it.
    directory = tmp_path_factory.mktemp("spark-catalog")
    session = (
        SparkSession.builder.master("local[2]").appName("table-health-level-4")
        .config("spark.jars.packages", f"org.apache.iceberg:iceberg-spark-runtime-3.5_2.12:{ICEBERG_VERSION},"
                                       "org.xerial:sqlite-jdbc:3.46.1.3")
        .config("spark.sql.extensions", "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions")
        .config(f"spark.sql.catalog.{CATALOG}", "org.apache.iceberg.spark.SparkCatalog")
        .config(f"spark.sql.catalog.{CATALOG}.catalog-impl", "org.apache.iceberg.jdbc.JdbcCatalog")
        .config(f"spark.sql.catalog.{CATALOG}.uri", f"jdbc:sqlite:{directory}/catalog.db")
        .config(f"spark.sql.catalog.{CATALOG}.warehouse", f"file://{directory}/w")
        .config(f"spark.sql.catalog.{CATALOG}.cache-enabled", "false")
        # Loopback only: a VPN on the LAN interface corrupts Spark's local jar transfer.
        .config("spark.driver.host", "127.0.0.1").config("spark.driver.bindAddress", "127.0.0.1")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    session.sparkContext.setLogLevel("OFF")
    session.sql(f"CREATE NAMESPACE IF NOT EXISTS {CATALOG}.{NAMESPACE}")
    yield session
    session.stop()


_counter = iter(range(10_000))


def register(spark, table) -> str:
    """Register the table's current metadata file in Spark's catalog under a fresh name."""
    name = f"{table.name()[-1]}_{next(_counter)}"
    spark.sql(f"CALL {CATALOG}.system.register_table(table => '{NAMESPACE}.{name}', "
              f"metadata_file => '{table.metadata_location}')")
    return name


def rewrite(spark, name):
    return spark.sql(f"CALL {CATALOG}.system.rewrite_data_files(table => '{NAMESPACE}.{name}', "
                     f"options => map('rewrite-all', 'true'))").collect()[0]


def rows(spark, name):
    return spark.sql(f"SELECT count(*) AS n FROM {CATALOG}.{NAMESPACE}.{name}").collect()[0].n


def last_operation(spark, name):
    return spark.sql(f"SELECT operation FROM {CATALOG}.{NAMESPACE}.{name}.snapshots "
                     f"ORDER BY committed_at DESC LIMIT 1").collect()[0].operation


@pytest.mark.parametrize("name", ["dup_separate_manifests", "dup_merged_manifest"])
def test_dedupe_unblocks_compaction(spark, writable_table, tmp_path, generated_at, name):
    table = writable_table(name)
    with pytest.raises(Exception, match="Invalid REPLACE operation"):
        rewrite(spark, register(spark, table))
    result = dedupe(table, TableRef(NAMESPACE, name), None, ReportStore(str(tmp_path / "r")), apply=True,
                    now=generated_at, run_id="2026-11-27T12-00-00Z-0001", out=io.StringIO(), sleep=lambda s: None)
    after = register(spark, table.refresh())
    distinct_rows = 6450 - result.plan.extra_rows
    assert rows(spark, after) == distinct_rows
    assert rewrite(spark, after).rewritten_data_files_count > 0
    assert last_operation(spark, after) == "replace"
    assert rows(spark, after) == distinct_rows  # compaction kept every row once


@pytest.mark.parametrize("name,error", [("poisoned_file_in_hour", "Unsupported type: long"),
                                        ("truncated_parquet", "S3 Access Denied Error")])
def test_quarantine_unblocks_compaction(spark, writable_table, tmp_path, generated_at, name, error):
    table = writable_table(name)
    with pytest.raises(Exception):
        rewrite(spark, register(spark, table))
    quarantine(table, TableRef(NAMESPACE, name), FakeEngine(failing_runs(generated_at, error)),
                        ReportStore(str(tmp_path / "r")), apply=True, max_rows=1000, now=generated_at,
                        run_id="2026-11-27T12-00-00Z-0002", corrupted_root="file://" + str(tmp_path / "corrupted"),
                        out=io.StringIO(), max_row_pct=5, sleep=lambda s: None)
    after = register(spark, table.refresh())
    assert rows(spark, after) == walk(table).live_rows  # Spark reads every row that is still live
    assert rewrite(spark, after).rewritten_data_files_count > 0
    assert last_operation(spark, after) == "replace"
