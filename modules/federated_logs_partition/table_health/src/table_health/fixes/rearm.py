"""fix rearm: turn a suspended optimizer off and on again, changing nothing but `enabled`."""
from __future__ import annotations

import copy
import json
import signal
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Optional

from .. import config
from ..checks import check
from ..checks.quick import consecutive_failures
from ..model import InvariantFailed, OptimizerState, Refused, TableRef, Verdict, utc_text


def _without_enabled(configuration: dict) -> dict:
    return {k: v for k, v in configuration.items() if k != "enabled"}


def restore_command(engine, ref: TableRef, saved: dict) -> str:
    catalog_id = getattr(engine, "catalog_id", None) or "<catalog-id>"
    return (f"aws glue update-table-optimizer --catalog-id {catalog_id} --database-name {ref.database} "
            f"--table-name {ref.table} --type compaction "
            f"--table-optimizer-configuration '{json.dumps(dict(saved, enabled=True))}'")


def not_suspended_reason(state: OptimizerState, now: datetime) -> Optional[str]:
    if not state.enabled:
        return "it is disabled"
    failures = consecutive_failures(state)
    if failures < config.Q1_BLOCK_FAILURES:
        return f"only the last {failures} runs failed (needs {config.Q1_BLOCK_FAILURES})"
    newest = max(r.started_at for r in state.runs)
    idle = (now - newest).total_seconds() / 3600
    if idle <= config.Q1_STALL_HOURS:
        return f"a run started {idle:.1f} h ago (needs none for {config.Q1_STALL_HOURS} h)"
    return None


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


@contextmanager
def _sigterm_as_interrupt():
    """A stopped Glue job gets SIGTERM; turn it into an exception so the restore still runs."""
    try:
        previous = signal.signal(signal.SIGTERM, _raise_interrupt)
    except ValueError:  # not the main thread
        previous = None
    try:
        yield
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _set_and_verify(engine, ref: TableRef, saved: dict, enabled: bool) -> None:
    engine.set_configuration(ref, dict(saved, enabled=enabled))
    back = engine.get_state(ref)
    if back is None:
        raise InvariantFailed("R1: the optimizer is gone after the update")
    if bool(back.configuration.get("enabled")) is not enabled:
        raise InvariantFailed(f"R2: enabled reads {back.configuration.get('enabled')} after setting it to {enabled}")
    changed = sorted(k for k in set(_without_enabled(saved)) | set(_without_enabled(back.configuration))
                     if saved.get(k) != back.configuration.get(k))
    if changed:
        raise InvariantFailed(f"R1: fields other than enabled changed: {', '.join(changed)}")


def _restore(engine, ref: TableRef, saved: dict, out: IO[str]) -> None:
    command = restore_command(engine, ref, saved)
    try:
        _set_and_verify(engine, ref, saved, enabled=True)
        print("optimizer restored to its saved configuration, enabled. To restore it again by hand:", file=out)
    except BaseException as e:
        print(f"COULD NOT RESTORE THE OPTIMIZER ({type(e).__name__}: {e}). Run this now:", file=out)
    print(f"  {command}", file=out, flush=True)


@contextmanager
def optimizer_disabled(engine, ref: TableRef, state: OptimizerState, store, out: IO[str]):
    """Disable the optimizer for the body, then enable it with the saved configuration.

    The optimizer ends enabled on every path, including failures and interrupts (R2), and every update sends
    the whole saved configuration with only `enabled` changed (R1).
    """
    saved = copy.deepcopy(state.configuration)
    store.write_json(f"optimizer/{ref}.before.json", saved)
    try:
        with _sigterm_as_interrupt():
            _set_and_verify(engine, ref, saved, enabled=False)
            yield saved
            _set_and_verify(engine, ref, saved, enabled=True)
    except BaseException as e:
        _restore(engine, ref, saved, out)
        if isinstance(e, InvariantFailed):
            raise
        raise InvariantFailed(f"{type(e).__name__} while the optimizer was disabled: {e}") from e


@dataclass
class RearmResult:
    saved: Optional[dict] = None
    applied: bool = False


def rearm(table, ref: TableRef, engine, store, *, now: datetime, apply: bool, run_id: str,
          out: Optional[IO[str]] = None) -> RearmResult:
    out = out or sys.stdout
    if engine is None:
        raise Refused("rearm needs the platform's managed compactor, and this catalog has no managed compactor")
    report = check(table, ref, engine, deep=False, now=now, run_id=run_id)
    state = engine.get_state(ref)
    if state is None:
        raise Refused("the table has no compaction optimizer")
    if any(r.status == "in_progress" for r in state.runs):
        raise Refused("a compaction run is in progress")
    reason = not_suspended_reason(state, now)
    if reason:
        raise Refused(f"the optimizer is not suspended: {reason}")
    blockers = sorted({f.code for f in report.findings if f.verdict is Verdict.BLOCKED and f.code != "Q1"})
    if blockers:
        raise Refused(f"{', '.join(blockers)} blocks compaction; re-arm only helps once nothing else blocks it")

    print(f"plan       disable and re-enable the compaction optimizer of {ref}; "
          f"the last {consecutive_failures(state)} runs failed and none started since "
          f"{utc_text(max(r.started_at for r in state.runs))}", file=out)
    store.write_json(f"plans/{ref}.rearm.json", {"table": str(ref), "action": "rearm", "configuration": state.configuration})
    result = RearmResult(saved=copy.deepcopy(state.configuration))
    if not apply:
        print("dry run: nothing changed. Re-run with --apply to re-arm.", file=out)
        return result
    with optimizer_disabled(engine, ref, state, store, out):
        pass
    result.applied = True
    store.append_line("actions.log", f"{utc_text(now)} rearm {ref}")
    print("re-armed: the optimizer was disabled and enabled again with its saved configuration (R1, R2 hold)",
          file=out)
    return result
