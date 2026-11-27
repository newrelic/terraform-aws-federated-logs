"""The text report: one block per table."""
from __future__ import annotations

import sys
from typing import IO, Optional

from ..model import TableReport


def _bytes(n: Optional[int]) -> str:
    if n is None:
        return "?"
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n} B"


def render_text(report: TableReport) -> str:
    head = f"{str(report.ref):<42} {report.verdict.name:<9} cause: {report.cause.value}"
    if report.cause_confirmed:
        head += " (confirmed)"
    lines = [head]
    for f in report.findings:
        lines.append(f"  {f.code:<3} {f.summary}")
        for path in f.files[:20]:
            lines.append(f"        {path}")
        if len(f.files) > 20:
            lines.append(f"        ... {len(f.files) - 20} more in the JSON report")
    if report.sizes:
        s = report.sizes
        lines.append(f"  sizes: metadata.json {_bytes(s['metadataBytes'])}, {s['snapshotCount']:,} snapshots, "
                     f"{s['manifestCount']:,} manifests ({_bytes(s['manifestBytes'])})")
    for note in report.notes:
        lines.append(f"  note: {note}")
    if report.next_steps:
        lines.append("Next")
        for i, step in enumerate(report.next_steps, 1):
            lines.append(f"  {i}. {step}")
    return "\n".join(lines) + "\n"


class StdoutSink:
    def __init__(self, stream: Optional[IO[str]] = None):
        self.stream = stream or sys.stdout

    def emit(self, report: TableReport) -> None:
        self.stream.write(render_text(report) + "\n")
        self.stream.flush()
