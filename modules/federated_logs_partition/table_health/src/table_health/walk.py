"""The manifest walk: one pass over every live data manifest of the current snapshot."""
from __future__ import annotations

import time
from collections import deque, namedtuple
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from pyiceberg.manifest import DataFile, DataFileContent, ManifestContent

# What the checks need from a reference. pyiceberg's DataFile also carries per-column stats, tens of KB
# per file on wide tables, so only duplicated and requested paths keep it.
LiveRef = namedtuple("LiveRef", "file_path record_count file_size_in_bytes partition spec_id")


@dataclass
class Walk:
    refs: List[LiveRef] = field(default_factory=list)
    duplicates: Dict[str, List[LiveRef]] = field(default_factory=dict)
    data_files: Dict[str, DataFile] = field(default_factory=dict)
    snapshot_id: Optional[int] = None

    @property
    def live_rows(self) -> int:
        return sum(r.record_count for r in self.refs)

    @property
    def paths(self) -> Set[str]:
        return {r.file_path for r in self.refs}


def _read_manifest(manifest, io, retries: int):
    for attempt in range(retries):
        try:
            entries = manifest.fetch_manifest_entry(io, discard_deleted=True)
            break
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)
    out = []
    for e in entries:
        df = e.data_file
        if df.content != DataFileContent.DATA:
            continue
        part = tuple(df.partition[i] for i in range(len(df.partition)))
        out.append((LiveRef(df.file_path, df.record_count, df.file_size_in_bytes, part, df.spec_id), df))
    return out


def walk(table, *, keep: Optional[Set[str]] = None, snapshot_id: Optional[int] = None, workers: int = 8,
         retries: int = 3) -> Walk:
    snap = table.snapshot_by_id(snapshot_id) if snapshot_id is not None else table.current_snapshot()
    result = Walk(snapshot_id=snap.snapshot_id if snap else None)
    if snap is None:
        return result
    io = table.io
    manifests = [m for m in snap.manifests(io) if m.content == ManifestContent.DATA]
    keep = keep or set()
    first: Dict[str, LiveRef] = {}

    todo = iter(manifests)
    with ThreadPoolExecutor(workers) as pool:
        # At most 2 * workers manifests in flight, so finished-but-unread results stay small.
        pending = deque(pool.submit(_read_manifest, m, io, retries) for _, m in zip(range(2 * workers), todo))
        while pending:
            entries = pending.popleft().result()
            nxt = next(todo, None)
            if nxt is not None:
                pending.append(pool.submit(_read_manifest, nxt, io, retries))
            for ref, df in entries:
                result.refs.append(ref)
                path = ref.file_path
                if path in keep and path not in result.data_files:
                    result.data_files[path] = df
                if path in result.duplicates:
                    result.duplicates[path].append(ref)
                elif path in first:
                    result.duplicates[path] = [first.pop(path), ref]
                    result.data_files.setdefault(path, df)
                else:
                    first[path] = ref
    return result
