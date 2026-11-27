"""Data model shared by checks, attribution, fixes and sinks."""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

try:
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore


class Verdict(enum.IntEnum):
    HEALTHY = 0
    WARN = 1
    STALLED = 2
    BLOCKED = 3


def worst(verdicts: Iterable[Verdict]) -> Verdict:
    return max(verdicts, default=Verdict.HEALTHY)


class Cause(str, enum.Enum):
    NONE = "NONE"
    FILE = "FILE"
    INFRA = "INFRA"
    BOTH = "BOTH"
    UNEXPLAINED = "UNEXPLAINED"


class Certainty(str, enum.Enum):
    CERTAIN = "certain"
    SUSPECTED = "suspected"
    NONE = "none"


@dataclass(frozen=True)
class TableRef:
    database: str
    table: str

    @classmethod
    def parse(cls, text: str) -> "TableRef":
        database, sep, table = text.partition(".")
        if not sep or not database or not table:
            raise ValueError(f"expected <database>.<table>, got {text!r}")
        return cls(database, table)

    def __str__(self) -> str:
        return f"{self.database}.{self.table}"


@dataclass
class Finding:
    code: str
    verdict: Verdict
    summary: str
    certainty: Certainty = Certainty.NONE
    files: List[str] = field(default_factory=list)
    rows: int = 0
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "code": self.code,
            "verdict": self.verdict.name,
            "certainty": self.certainty.value,
            "summary": self.summary,
            "files": list(self.files),
            "rows": self.rows,
            "detail": self.detail,
        }


NUMBER_KEYS = (
    "hoursSinceReplace",
    "consecutiveFailures",
    "extraRefs",
    "manifestCount",
    "manifestBytes",
    "metadataBytes",
    "snapshotCount",
    "quarantinedFiles",
    "quarantinedRows",
)


def empty_numbers() -> Dict[str, Optional[int]]:
    numbers: Dict[str, Optional[int]] = {k: 0 for k in NUMBER_KEYS}
    numbers["hoursSinceReplace"] = None  # unknown until a replace snapshot is in the retained history
    return numbers


@dataclass
class OptimizerRun:
    started_at: datetime
    ended_at: Optional[datetime]
    status: str  # completed, failed or in_progress
    error: Optional[str] = None


@dataclass
class OptimizerState:
    enabled: bool
    configuration: dict  # the full Glue configuration, unmodified
    runs: List[OptimizerRun]  # newest first


class Engine(Protocol):
    """A managed compactor. None means the platform has none."""

    def get_state(self, ref: TableRef) -> Optional[OptimizerState]: ...

    def set_configuration(self, ref: TableRef, configuration: dict) -> None: ...

    def can_read_table_location(self, ref: TableRef) -> bool: ...


def utc_text(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class TableReport:
    run_id: str
    setup: str
    ref: TableRef
    checked_at: datetime
    findings: List[Finding] = field(default_factory=list)
    cause: Cause = Cause.NONE
    cause_confirmed: bool = False
    numbers: Dict[str, Optional[int]] = field(default_factory=empty_numbers)
    next_steps: List[str] = field(default_factory=list)
    sizes: Optional[dict] = None
    deep: Optional[dict] = None
    # Kept for attribution and fixes; never serialized, because error text can hold paths.
    failed_runs: List[OptimizerRun] = field(default_factory=list, repr=False)
    optimizer: Optional[OptimizerState] = field(default=None, repr=False)
    attribution: Any = field(default=None, repr=False)
    notes: List[str] = field(default_factory=list)

    @property
    def verdict(self) -> Verdict:
        return worst(f.verdict for f in self.findings)

    def finding(self, code: str) -> Optional[Finding]:
        return next((f for f in self.findings if f.code == code), None)

    def to_json(self) -> dict:
        doc = {
            "schema": 1,
            "runId": self.run_id,
            "setup": self.setup,
            "table": str(self.ref),
            "checkedAt": utc_text(self.checked_at),
            "verdict": self.verdict.name,
            "cause": self.cause.value,
            "causeConfirmed": self.cause_confirmed,
            "findings": [f.to_json() for f in self.findings],
            "numbers": dict(self.numbers),
            "nextSteps": list(self.next_steps),
        }
        if self.sizes is not None:
            doc["sizes"] = self.sizes
        if self.deep is not None:
            doc["deep"] = self.deep
        return doc


class Sink(Protocol):
    def emit(self, report: TableReport) -> None: ...


class Refused(Exception):
    """A limit, gate or precondition stopped a command. The CLI prints `refused: <rule>` and exits 2."""

    def __init__(self, rule: str):
        super().__init__(rule)
        self.rule = rule


class InvariantFailed(Exception):
    """A fix committed and a post-condition doesn't hold. The CLI exits 1."""
