"""Level 2: Q1 decisions from Glue-shaped optimizer responses, through botocore's Stubber."""
from __future__ import annotations

import json
from datetime import datetime

import boto3
import pytest
from botocore.stub import Stubber

from conftest import FIXTURES
from table_health.aws.optimizer import GlueEngine, run_status
from table_health.aws.s3 import bucket_root, s3_object_arn
from table_health.checks.quick import q1_optimizer
from table_health.model import TableRef, Verdict

REF = TableRef("fed_logs_acme", "logs_app")
ACCOUNT = "111122223333"
IDS = {"CatalogId": ACCOUNT, "DatabaseName": REF.database, "TableName": REF.table, "Type": "compaction"}
CASES = sorted(p.stem for p in (FIXTURES / "optimizer_states").glob("compaction_*.json"))


def _dates(v):
    if isinstance(v, dict):
        return {k: _dates(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dates(x) for x in v]
    if isinstance(v, str) and len(v) > 19 and v[4] == "-" and v[10] == "T":
        return datetime.fromisoformat(v)
    return v


def client(service):
    return boto3.client(service, region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x")


def stub_state(glue, doc):
    stub = Stubber(glue)
    stub.add_response("get_table_optimizer", _dates(doc["get_table_optimizer"]), IDS)
    stub.add_response("list_table_optimizer_runs", _dates(doc["list_table_optimizer_runs"]), dict(IDS, MaxResults=20))
    return stub


@pytest.mark.parametrize("name", CASES)
def test_q1_from_fixture(name):
    doc = json.loads((FIXTURES / "optimizer_states" / f"{name}.json").read_text())
    glue = client("glue")
    with stub_state(glue, doc) as stub:
        state = GlueEngine(glue, catalog_id=ACCOUNT).get_state(REF)
        stub.assert_no_pending_responses()
    now = datetime.fromisoformat(doc["generated_at"])
    want = doc["expected"]["verdict"]
    if name == "compaction_never_run":
        assert q1_optimizer(state, now, has_old_data=True).verdict is Verdict.WARN
        assert q1_optimizer(state, now, has_old_data=False) is None
        return
    finding = q1_optimizer(state, now, has_old_data=True)
    if name == "compaction_completed_but_empty":
        assert finding is None  # Q2 catches this one, not Q1
        return
    got = finding.verdict.name if finding else "HEALTHY"
    assert got == want
    if name == "compaction_suspended":
        assert finding.detail["suspected"] is True and finding.detail["consecutiveFailures"] == 4


def test_state_keeps_the_full_configuration_and_error_text():
    doc = json.loads((FIXTURES / "optimizer_states" / "compaction_suspended.json").read_text())
    glue = client("glue")
    with stub_state(glue, doc):
        state = GlueEngine(glue, catalog_id=ACCOUNT).get_state(REF)
    assert state.configuration == doc["get_table_optimizer"]["TableOptimizer"]["configuration"]
    assert [r.status for r in state.runs] == ["failed"] * 4 + ["completed"]
    assert state.runs[0].error.startswith("Invalid REPLACE operation")
    assert state.runs[0].started_at > state.runs[1].started_at


def test_missing_optimizer_is_none():
    glue = client("glue")
    with Stubber(glue) as stub:
        stub.add_client_error("get_table_optimizer", "EntityNotFoundException", "no optimizer")
        assert GlueEngine(glue, catalog_id=ACCOUNT).get_state(REF) is None


def test_set_configuration_sends_it_unmodified():
    # botocore validates requests against its model, so only modeled fields can round-trip through a client.
    config = json.loads((FIXTURES / "optimizer_states" / "rearm_before.json").read_text())["before"]
    config = dict(config, enabled=False)
    glue = client("glue")
    with Stubber(glue) as stub:
        stub.add_response("update_table_optimizer", {}, dict(IDS, TableOptimizerConfiguration=config))
        GlueEngine(glue, catalog_id=ACCOUNT).set_configuration(REF, config)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("event,end,status", [
    ("completed", None, "completed"), ("failed", None, "failed"), ("starting", None, "in_progress"),
    ("in_progress", None, "in_progress"), ("completed", "2026-11-27T00:00:00+00:00", "completed"),
])
def test_run_status_follows_event_type(event, end, status):
    assert run_status(event, end) == status


@pytest.mark.parametrize("decision,expected", [("allowed", True), ("implicitDeny", False), ("explicitDeny", False)])
def test_can_read_table_location(decision, expected):
    glue, iam = client("glue"), client("iam")
    doc = json.loads((FIXTURES / "optimizer_states" / "compaction_healthy.json").read_text())
    role = doc["get_table_optimizer"]["TableOptimizer"]["configuration"]["roleArn"]
    with Stubber(glue) as gs, Stubber(iam) as iam_stub:
        gs.add_response("get_table_optimizer", _dates(doc["get_table_optimizer"]), None)
        gs.add_response("list_table_optimizer_runs", _dates(doc["list_table_optimizer_runs"]), None)
        gs.add_response("get_table", {"Table": {"Name": REF.table, "StorageDescriptor": {
            "Location": "s3://acme-data/warehouse/fed_logs_acme.db/logs_app"}}},
            {"CatalogId": ACCOUNT, "DatabaseName": REF.database, "Name": REF.table})
        iam_stub.add_response("simulate_principal_policy",
                         {"EvaluationResults": [{"EvalActionName": "s3:GetObject", "EvalDecision": decision}]},
                         {"PolicySourceArn": role, "ActionNames": ["s3:GetObject"],
                          "ResourceArns": ["arn:aws:s3:::acme-data/warehouse/fed_logs_acme.db/logs_app/*"]})
        assert GlueEngine(glue, iam, catalog_id=ACCOUNT).can_read_table_location(REF) is expected


def test_s3_helpers():
    assert s3_object_arn("s3://b/warehouse/t/") == "arn:aws:s3:::b/warehouse/t/*"
    assert s3_object_arn("s3a://b/warehouse/t") == "arn:aws:s3:::b/warehouse/t/*"
    assert bucket_root("s3://b/warehouse/t") == "s3://b"
    with pytest.raises(ValueError):
        s3_object_arn("file:///tmp/x")
