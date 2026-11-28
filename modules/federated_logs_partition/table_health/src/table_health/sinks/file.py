"""The report directory: report.json, report.md, plans/, optimizer/, actions.log. Local or s3://."""
from __future__ import annotations

import json
import os
from typing import List, Mapping, Optional

from ..model import TableReport
from .stdout import render_text


class ReportStore:
    """Writes files under one root: a local directory, or an s3:// prefix through pyiceberg's FileIO."""

    def __init__(self, root: str, properties: Optional[Mapping[str, str]] = None):
        self.root = root.rstrip("/")
        self.remote = "://" in self.root and not self.root.startswith("file://")
        self._io = None
        if self.remote:
            from pyiceberg.io import load_file_io

            self._io = load_file_io(dict(properties or {}), self.root)

    def path(self, relpath: str) -> str:
        return f"{self.root}/{relpath}"

    def write_bytes(self, relpath: str, data: bytes) -> str:
        path = self.path(relpath)
        if self.remote:
            with self._io.new_output(path).create(overwrite=True) as f:
                f.write(data)
        else:
            local = path[len("file://"):] if path.startswith("file://") else path
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(local, "wb") as f:
                f.write(data)
        return path

    def write_text(self, relpath: str, text: str) -> str:
        return self.write_bytes(relpath, text.encode())

    def write_json(self, relpath: str, obj) -> str:
        return self.write_text(relpath, json.dumps(obj, indent=2, default=str) + "\n")

    def append_line(self, relpath: str, line: str, _lines: Optional[List[str]] = None) -> None:
        """Object stores can't append, so the store keeps the log and rewrites it whole."""
        self._log = getattr(self, "_log", {})
        self._log.setdefault(relpath, []).append(line)
        self.write_text(relpath, "\n".join(self._log[relpath]) + "\n")


class FileSink:
    def __init__(self, store: ReportStore):
        self.store = store
        self.reports: List[TableReport] = []

    def emit(self, report: TableReport) -> None:
        """Rewrite both files after every table, so a timeout or a crash keeps what was already checked."""
        self.reports.append(report)
        self.store.write_json("report.json", [r.to_json() for r in self.reports])
        self.store.write_text("report.md", "\n".join(render_text(r) for r in self.reports))

    def close(self) -> None:
        pass
