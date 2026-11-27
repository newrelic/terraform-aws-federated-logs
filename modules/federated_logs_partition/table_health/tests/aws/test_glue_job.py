from __future__ import annotations

import runpy
import sys
import types
from pathlib import Path

import pytest

from table_health.aws.glue_job import environment_from_job_arguments, job_arguments
from table_health.cli import catalog_properties

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "table_health_job.py"

GLUE_ARGV = ["table_health_job.py", "--JOB_ID", "j_1", "--CLI", "fix dedupe fed_logs.logs_app --apply",
             "--SETUP", "acme", "--REPORT_BUCKET", "newrelic-fed-logs-acme-artifacts", "--NR_ACCOUNT_ID", "",
             "--job-bookmark-option", "job-bookmark-disable", "--JOB_RUN_ID", "jr_1"]


def test_job_arguments_parse_glue_pairs():
    args = job_arguments(GLUE_ARGV[1:])
    assert args["CLI"] == "fix dedupe fed_logs.logs_app --apply"
    assert args["SETUP"] == "acme" and args["NR_ACCOUNT_ID"] == ""
    assert args["job-bookmark-option"] == "job-bookmark-disable"


def test_environment_selects_the_glue_catalog_and_passes_known_arguments():
    env = environment_from_job_arguments(GLUE_ARGV, {"AWS_REGION": "us-west-2", "PATH": "/bin"})
    assert env["SETUP"] == "acme" and env["REPORT_BUCKET"] == "newrelic-fed-logs-acme-artifacts"
    assert "NR_ACCOUNT_ID" not in env  # empty arguments mean "not configured"
    assert env["PATH"] == "/bin"
    name, props = catalog_properties(env)
    assert name == "glue"
    assert props["type"] == "glue" and props["glue.region"] == "us-west-2" and props["s3.region"] == "us-west-2"


def test_environment_without_a_region_leaves_it_to_the_runtime():
    _, props = catalog_properties(environment_from_job_arguments(GLUE_ARGV, {}))
    assert "glue.region" not in props and props["type"] == "glue"


def test_job_script_calls_main_with_the_split_command(monkeypatch):
    utils = types.ModuleType("awsglue.utils")
    utils.getResolvedOptions = lambda argv, names: {n: job_arguments(argv[1:])[n] for n in names}
    monkeypatch.setitem(sys.modules, "awsglue", types.ModuleType("awsglue"))
    monkeypatch.setitem(sys.modules, "awsglue.utils", utils)
    calls = []

    import table_health.cli

    monkeypatch.setattr(table_health.cli, "main", lambda argv, env: calls.append((argv, env)) or 2)
    monkeypatch.setattr(sys, "argv", GLUE_ARGV)
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert e.value.code == 2
    ((argv, env),) = calls
    assert argv == ["fix", "dedupe", "fed_logs.logs_app", "--apply"]
    assert env["SETUP"] == "acme"
