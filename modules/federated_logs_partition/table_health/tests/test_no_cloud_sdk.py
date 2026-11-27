"""Level 6: the core package imports no cloud SDK. Only table_health/aws/ may import boto3 or botocore."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import table_health

SRC = Path(table_health.__file__).parent
FORBIDDEN = {"boto3", "botocore"}


def _core_modules():
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel.parts[0] == "aws":
            continue
        yield path


def test_no_boto3_import_outside_aws():
    offenders = []
    for path in _core_modules():
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            offenders += [f"{path.relative_to(SRC)}: {n}" for n in names if n.split(".")[0] in FORBIDDEN]
    assert offenders == []


def test_import_does_not_load_boto3():
    modules = sorted(
        "table_health." + ".".join(p.relative_to(SRC).with_suffix("").parts).replace(".__init__", "")
        for p in _core_modules()
    )
    modules = [m.replace("table_health.__init__", "table_health") for m in modules]
    code = (
        "import importlib, sys\n"
        f"for m in {modules!r}: importlib.import_module(m)\n"
        f"loaded = sorted(n for n in sys.modules if n.split('.')[0] in {sorted(FORBIDDEN)!r})\n"
        "print(','.join(loaded))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""
