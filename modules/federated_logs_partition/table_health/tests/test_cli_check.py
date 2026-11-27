from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from table_health.cli import catalog_properties, main


def catalog_env(root: Path, **extra) -> dict:
    env = {
        "PYICEBERG_DEFAULT_CATALOG": "local",
        "PYICEBERG_CATALOG__LOCAL__TYPE": "sql",
        "PYICEBERG_CATALOG__LOCAL__URI": f"sqlite:///{root}/catalog.db",
        "PYICEBERG_CATALOG__LOCAL__WAREHOUSE": f"file://{root}/warehouse",
    }
    env.update(extra)
    return env


def test_catalog_properties_follow_pyiceberg_env_naming():
    name, props = catalog_properties({"PYICEBERG_DEFAULT_CATALOG": "glue", "PYICEBERG_CATALOG__GLUE__TYPE": "glue",
                                      "PYICEBERG_CATALOG__GLUE__GLUE__REGION": "us-west-2",
                                      "PYICEBERG_CATALOG__GLUE__S3__CONNECT_TIMEOUT": "30", "OTHER": "x"})
    assert name == "glue"
    assert props == {"type": "glue", "glue.region": "us-west-2", "s3.connect-timeout": "30"}


def test_check_one_table_prints_the_text_report(tables_root, capsys):
    assert main(["check", "fed_logs_test.dup_separate_manifests", "--deep"], catalog_env(tables_root)) == 0
    out = capsys.readouterr().out
    assert "fed_logs_test.dup_separate_manifests" in out and "BLOCKED" in out
    assert "  D1 " in out and "table-health fix dedupe fed_logs_test.dup_separate_manifests --apply" in out


def test_check_database_json_lists_every_table(tables_root, capsys):
    assert main(["check", "fed_logs_test", "--json"], catalog_env(tables_root)) == 0
    reports = json.loads(capsys.readouterr().out)
    assert len(reports) == 15
    assert {r["table"].split(".")[1] for r in reports} >= {"healthy", "truncated_parquet"}
    assert all(r["schema"] == 1 for r in reports)


def test_check_writes_report_files_to_the_report_dir(tables_root, tmp_path, capsys):
    env = catalog_env(tables_root, TABLE_HEALTH_REPORT_DIR=str(tmp_path / "reports"))
    assert main(["check", "fed_logs_test.healthy"], env) == 0
    (run_dir,) = (tmp_path / "reports" / "table-health").iterdir()
    reports = json.loads((run_dir / "report.json").read_text())
    assert [r["table"] for r in reports] == ["fed_logs_test.healthy"]
    assert "fed_logs_test.healthy" in (run_dir / "report.md").read_text()


def test_check_unknown_table_exits_1_and_still_reports_the_rest(tables_root, capsys):
    assert main(["check", "fed_logs_test.nope"], catalog_env(tables_root)) == 1
    assert "fed_logs_test.nope" in capsys.readouterr().err


def _tree_digest(root: Path) -> dict:
    out = {}
    for dirpath, _, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() if p.stat().st_size < 5_000_000 else p.stat().st_size
    return out


def test_check_is_read_only(tables_root, capsys):
    """Level 5: check writes nothing to the catalog, the warehouse or the data files."""
    before = _tree_digest(tables_root)
    assert main(["check", "fed_logs_test", "--deep"], catalog_env(tables_root)) == 0
    assert _tree_digest(tables_root) == before
