"""fix restore: add a quarantined file back to its table, from the copy its audit record names."""
from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Callable, Optional

from pyiceberg.manifest import DataFile, DataFileContent, FileFormat
from pyiceberg.typedef import Record

from .. import config
from ..model import InvariantFailed, Refused, TableRef, utc_text
from ..walk import walk
from .invariants import commit_with_retry, find_our_snapshot, others_rows, snapshot_properties
from .quarantine import checksum, copy_object


@dataclass
class RestoreResult:
    path: Optional[str] = None
    copied_back: bool = False
    committed: Optional[int] = None


def _read(io, path: str) -> bytes:
    with io.new_input(path).open() as f:
        return f.read()


def _exists(io, path: str) -> bool:
    try:
        len(io.new_input(path))
        return True
    except (FileNotFoundError, OSError):
        return False


def restore(table, ref: TableRef, copy_path: str, store, *, apply: bool, now: datetime, run_id: str,
            out: Optional[IO[str]] = None, sleep: Callable[[float], None] = time.sleep,
            retries: int = config.COMMIT_RETRIES) -> RestoreResult:
    out = out or sys.stdout
    io = table.io
    audit_path = copy_path.rsplit("/", 1)[0] + "/audit.json"
    try:
        audit = json.loads(_read(io, audit_path))
    except (FileNotFoundError, OSError):
        raise Refused(f"no audit record next to {copy_path}")
    entry = next((e for e in audit.get("files", []) if e.get("copyPath") == copy_path), None)
    if entry is None:
        raise Refused(f"the audit record {audit_path} doesn't name {copy_path}")
    if audit.get("table") != str(ref):
        raise Refused(f"the audit record belongs to {audit.get('table')}, not {ref}")
    try:
        found = checksum(io, copy_path)
    except (FileNotFoundError, OSError):
        raise Refused(f"the copy {copy_path} is missing")
    if found != (entry["size"], entry["checksum"]):
        raise Refused("the copy doesn't match its audit record (size or checksum)")
    before = walk(table)
    if entry["path"] in before.paths:
        raise Refused("the file is already live in the table")
    if table.spec().spec_id != entry["specId"]:
        raise Refused(f"the file was written under partition spec {entry['specId']}; "
                      f"the table's spec is now {table.spec().spec_id}")
    original_there = _exists(io, entry["path"])

    result = RestoreResult(path=entry["path"])
    print(f"plan       add {entry['path']} back to {ref} ({entry['rows']:,} rows, hour {entry['hour']})"
          + ("" if original_there else f", copying it back from {copy_path} first"), file=out)
    if not apply:
        print("dry run: nothing changed. Re-run with --apply to restore.", file=out)
        return result

    if not original_there:
        copy_object(io, copy_path, entry["path"])
        if checksum(io, entry["path"]) != (entry["size"], entry["checksum"]):
            raise InvariantFailed("the file copied back doesn't match its audit record")
        result.copied_back = True
    data_file = DataFile.from_args(
        content=DataFileContent.DATA, file_path=entry["path"], file_format=FileFormat.PARQUET,
        partition=Record(*entry["partition"]), record_count=entry["rows"],
        file_size_in_bytes=entry.get("manifestSize", entry["size"]))
    props = snapshot_properties(run_id, "restore", 1, entry["rows"])

    def attempt(t):
        with t.transaction() as tx:
            with tx.update_snapshot(snapshot_properties=props).fast_append() as fa:
                fa.append_data_file(data_file)
        return t

    _, _, table = commit_with_retry(table, attempt, retries=retries, sleep=sleep, out=out)
    ours = find_our_snapshot(table, run_id, "restore")
    result.committed = ours.snapshot_id
    store.append_line("actions.log", f"{utc_text(now)} restore {ref} snapshot {ours.snapshot_id} {entry['path']}")
    _, rows, _ = others_rows(table, ours.snapshot_id, before.snapshot_id)
    after = walk(table, snapshot_id=ours.snapshot_id)
    refs = sum(1 for r in after.refs if r.file_path == entry["path"])
    if refs != 1 or after.live_rows != before.live_rows + entry["rows"] + rows:
        raise InvariantFailed(f"X4: {refs} live references and {after.live_rows:,} live rows after the restore "
                              f"(expected 1 and {before.live_rows + entry['rows'] + rows:,})")
    print(f"restored   {entry['path']} in snapshot {ours.snapshot_id}", file=out)
    return result
