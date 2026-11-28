"""Attribution: did specific files or infrastructure make compaction fail? Evidence A must agree with evidence B."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from . import config
from .model import Cause, Certainty, Finding, OptimizerRun

# (class, patterns, findings that explain it). First match wins; matching is case-insensitive.
ERROR_CLASSES = [
    # The second pattern is Glue's own wording, recorded in the sandbox (2026-11-28).
    ("DUPLICATE_REFS", [r"Invalid REPLACE operation", r"could have added duplicate rows"], {"D1"}),
    # "Unsupported operation invoked" is Glue's text for a mistyped column, and also for the RLE page v2
    # failure, which has no F1, so that case stays UNEXPLAINED.
    ("TYPE_MISMATCH", [r"Unsupported type", r"ClassCastException", r"Unsupported operation invoked"], {"F1"}),
    ("COLUMN_COLLISION", [r"Multiple entries with same key"], {"Q5", "F2"}),
    # \bEOF so that EOFException matches and words such as "thereof" don't.
    ("UNREADABLE", [r"Access ?Denied", r"NoSuchKey", r"\bEOF", r"magic number", r"not a Parquet file",
                    r"Could not read footer"], {"F3"}),
    # Provisional: no infrastructure failure of the compactor is recorded yet. PR 6 replaces these with real text.
    ("INFRA", [r"SlowDown", r"Throttl", r"Rate exceeded", r"timed out", r"OutOfMemory", r"Container killed",
               r"ExecutorLostFailure", r"exit code 137"], set()),
]
UNKNOWN = "UNKNOWN"
EVIDENCE_B = {"D1", "F1", "F2", "F3", "Q5"}
FILE_FINDINGS = ("F1", "F2", "F3")

_COMPILED = [(cls, [re.compile(p, re.IGNORECASE) for p in patterns], needs) for cls, patterns, needs in ERROR_CLASSES]
_NEEDS = {cls: needs for cls, _, needs in ERROR_CLASSES}


def classify(error: Optional[str]) -> str:
    for cls, patterns, _ in _COMPILED:
        if error and any(p.search(error) for p in patterns):
            return cls
    return UNKNOWN


@dataclass
class Attribution:
    cause: Cause = Cause.NONE
    classes: Dict[str, Cause] = field(default_factory=dict)
    resource_limits: bool = False

    @property
    def explained(self) -> List[str]:
        return sorted(c for c, d in self.classes.items() if d in (Cause.FILE, Cause.BOTH))

    @property
    def unexplained(self) -> List[str]:
        return sorted(c for c, d in self.classes.items() if d is Cause.UNEXPLAINED)


def _certain_codes(findings: Iterable[Finding]) -> set:
    return {f.code for f in findings if f.certainty is Certainty.CERTAIN and f.code in EVIDENCE_B}


def _decide(cls: str, certain: set, *, can_read_location: Callable[[], Optional[bool]], coverage_complete: bool,
            q3_over: bool, consecutive_failures: int) -> Cause:
    if cls in ("DUPLICATE_REFS", "TYPE_MISMATCH", "COLUMN_COLLISION"):
        return Cause.FILE if _NEEDS[cls] & certain else Cause.UNEXPLAINED
    if cls == "UNREADABLE":
        if "F3" in certain:
            return Cause.FILE
        if not coverage_complete:
            return Cause.UNEXPLAINED
        return Cause.INFRA if can_read_location() is False else Cause.UNEXPLAINED
    if cls == "INFRA":
        if certain:
            return Cause.BOTH
        return Cause.INFRA if coverage_complete else Cause.UNEXPLAINED
    if certain:
        return Cause.FILE
    if q3_over and consecutive_failures >= config.Q1_WARN_FAILURES and coverage_complete:
        return Cause.INFRA  # resource limits: large metadata and repeated failures that nothing else explains
    return Cause.UNEXPLAINED


def attribute(
    failed_runs: Sequence[OptimizerRun],
    findings: Sequence[Finding],
    *,
    can_read_location: Callable[[], bool],
    coverage_complete: bool,
    consecutive_failures: int,
) -> Attribution:
    if not failed_runs:
        return Attribution()
    certain = _certain_codes(findings)
    q3_over = any(f.code == "Q3" for f in findings)
    read_once: Dict[str, bool] = {}

    def can_read() -> Optional[bool]:
        """None when the answer itself failed: an unknown is never evidence of an infrastructure cause."""
        if "v" not in read_once:
            try:
                read_once["v"] = can_read_location()
            except Exception:
                read_once["v"] = None
        return read_once["v"]

    result = Attribution()
    for run in failed_runs:
        cls = classify(run.error)
        if cls not in result.classes:
            result.classes[cls] = _decide(cls, certain, can_read_location=can_read, coverage_complete=coverage_complete,
                                          q3_over=q3_over, consecutive_failures=consecutive_failures)
            if cls == UNKNOWN and result.classes[cls] is Cause.INFRA:
                result.resource_limits = True
    decisions = set(result.classes.values())
    if Cause.UNEXPLAINED in decisions:
        result.cause = Cause.UNEXPLAINED
    elif decisions == {Cause.FILE}:
        result.cause = Cause.FILE
    elif decisions == {Cause.INFRA}:
        result.cause = Cause.INFRA
    else:
        result.cause = Cause.BOTH
    return result


@dataclass
class FixGate:
    dedupe: bool = False
    dedupe_refusal: Optional[str] = None
    quarantine_files: List[str] = field(default_factory=list)
    quarantine_refusal: Optional[str] = None

    @property
    def reasons(self) -> List[str]:
        return [r for r in (self.dedupe_refusal, self.quarantine_refusal) if r]


def fix_gate(cause: Cause, findings: Sequence[Finding]) -> FixGate:
    gate = FixGate()
    d1 = next((f for f in findings if f.code == "D1"), None)
    if d1 is None:
        gate.dedupe_refusal = "no file is referenced more than once"
    elif not d1.detail.get("consistent"):
        gate.dedupe_refusal = "duplicates disagree on row count, size or partition"
    elif d1.detail.get("extraRefPct", 100) > config.DEDUPE_MAX_EXTRA_PCT:
        gate.dedupe_refusal = (f"extra references are {d1.detail['extraRefPct']}% of live references "
                               f"(limit {config.DEDUPE_MAX_EXTRA_PCT}%)")
    elif cause not in (Cause.FILE, Cause.BOTH, Cause.NONE):
        gate.dedupe_refusal = f"cause is {cause.value}: dedupe needs FILE, BOTH or NONE"
    else:
        gate.dedupe = True

    files = [p for f in findings if f.code in FILE_FINDINGS and f.certainty is Certainty.CERTAIN for p in f.files]
    if not files:
        gate.quarantine_refusal = "no file has a certain F1, F2 or F3 finding"
    elif cause not in (Cause.FILE, Cause.BOTH):
        gate.quarantine_refusal = f"cause is {cause.value}: quarantine needs FILE or BOTH"
    else:
        gate.quarantine_files = sorted(set(files))
    return gate


def failed_runs_since_last_replace(runs: Sequence[OptimizerRun], snaps) -> List[OptimizerRun]:
    """Failed runs that started after the newest replace snapshot (all of them when none is retained)."""
    last_replace = next((s.timestamp for s in snaps if s.operation == "replace"), None)
    return [r for r in runs if r.status == "failed" and (last_replace is None or r.started_at > last_replace)]


def cause_confirmed(snaps) -> bool:
    """A replace snapshot landed after one of our fixes. `snaps` is newest first."""
    seen_replace = False
    for s in snaps:
        if s.operation == "replace":
            seen_replace = True
        elif seen_replace and config.PROP_ACTION in s.summary:
            return True
    return False
