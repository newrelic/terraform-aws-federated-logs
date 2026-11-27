"""The Glue table optimizer as an Engine."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .. import config
from ..model import OptimizerRun, OptimizerState, TableRef
from .s3 import s3_object_arn


def run_status(event_type: str, end: Optional[object]) -> str:
    """Map Glue's eventType to completed, failed or in_progress. A finished run may lack an end time."""
    if event_type in ("completed", "failed"):
        return event_type
    return "in_progress"


def _utc(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class GlueEngine:
    def __init__(self, glue, iam=None, *, catalog_id: str):
        self.glue, self.iam, self.catalog_id = glue, iam, catalog_id

    def _ids(self, ref: TableRef) -> dict:
        # The optimizer APIs require CatalogId: the account that owns the Glue catalog.
        return {"CatalogId": self.catalog_id, "DatabaseName": ref.database, "TableName": ref.table,
                "Type": "compaction"}

    def get_state(self, ref: TableRef) -> Optional[OptimizerState]:
        try:
            got = self.glue.get_table_optimizer(**self._ids(ref))
        except self.glue.exceptions.EntityNotFoundException:
            return None
        configuration = got["TableOptimizer"]["configuration"]
        listed = self.glue.list_table_optimizer_runs(MaxResults=config.OPTIMIZER_RUN_HISTORY, **self._ids(ref))
        runs = [
            OptimizerRun(
                started_at=_utc(r["startTimestamp"]),
                ended_at=_utc(r.get("endTimestamp")),
                status=run_status(r.get("eventType", ""), r.get("endTimestamp")),
                error=r.get("error"),
            )
            for r in listed.get("TableOptimizerRuns", [])
            if r.get("startTimestamp") is not None
        ]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return OptimizerState(enabled=bool(configuration.get("enabled")), configuration=configuration, runs=runs)

    def set_configuration(self, ref: TableRef, configuration: dict) -> None:
        self.glue.update_table_optimizer(TableOptimizerConfiguration=configuration, **self._ids(ref))

    def table_location(self, ref: TableRef) -> str:
        table = self.glue.get_table(CatalogId=self.catalog_id, DatabaseName=ref.database, Name=ref.table)["Table"]
        location = (table.get("StorageDescriptor") or {}).get("Location")
        if not location:
            metadata = (table.get("Parameters") or {}).get("metadata_location", "")
            location = metadata.rsplit("/metadata/", 1)[0]
        return location

    def can_read_table_location(self, ref: TableRef) -> bool:
        state = self.get_state(ref)
        role = (state.configuration if state else {}).get("roleArn")
        if not role or self.iam is None:
            return False
        result = self.iam.simulate_principal_policy(
            PolicySourceArn=role, ActionNames=["s3:GetObject"], ResourceArns=[s3_object_arn(self.table_location(ref))])
        decisions = [r["EvalDecision"] for r in result.get("EvaluationResults", [])]
        return bool(decisions) and all(d == "allowed" for d in decisions)
