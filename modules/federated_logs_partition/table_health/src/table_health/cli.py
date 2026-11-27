"""Command line: argument parsing, exit codes, and wiring the catalog, engine and sinks to the commands."""
from __future__ import annotations

import argparse
import os
import secrets
import sys
from datetime import datetime
from typing import List, Mapping, Optional

from .model import InvariantFailed, Refused, TableRef

EXIT_OK = 0
EXIT_INVARIANT = 1
EXIT_REFUSED = 2
EXIT_USAGE = 3


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # argparse would exit 2, which the spec reserves for refusals
        raise UsageError(f"{self.prog}: {message}")


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}")
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more: {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="table-health")
    commands = parser.add_subparsers(dest="command", parser_class=_Parser, required=True)

    check = commands.add_parser("check", help="read-only health check of one table or every table in a database")
    check.add_argument("target", metavar="<database>[.<table>]")
    check.add_argument("--deep", action="store_true", help="walk the manifests even when no quick check flags the table")
    check.add_argument("--json", action="store_true", help="print the report as JSON")

    fix = commands.add_parser("fix", help="change one thing; a dry run unless --apply")
    actions = fix.add_subparsers(dest="action", parser_class=_Parser, required=True)
    for name in ("dedupe", "rearm", "quarantine", "restore"):
        action = actions.add_parser(name)
        action.add_argument("table", metavar="<database>.<table>")
        action.add_argument("--apply", action="store_true", help="write; without it the command only prints its plan")
        if name == "quarantine":
            action.add_argument("--max-rows", type=_positive_int, metavar="N",
                                help="required with --apply: the most rows this run may hide")
        if name == "restore":
            action.add_argument("--file", required=True, metavar="<path>", help="the copy under corrupted/")
    return parser


def parse_args(argv: List[str]) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    if args.command == "check":
        if not args.target or args.target.count(".") > 1 or args.target.startswith(".") or args.target.endswith("."):
            raise UsageError(f"table-health check: expected <database>[.<table>], got {args.target!r}")
        return args
    try:
        args.ref = TableRef.parse(args.table)
    except ValueError as e:
        raise UsageError(f"table-health fix {args.action}: {e}")
    if args.action == "quarantine":
        if args.apply and args.max_rows is None:
            raise UsageError("table-health fix quarantine: --apply needs --max-rows N, the rows this run may hide")
        if not args.apply and args.max_rows is not None:
            raise UsageError("table-health fix quarantine: --max-rows only goes with --apply")
    return args


def new_run_id(now: datetime, rand: Optional[str] = None) -> str:
    return now.strftime("%Y-%m-%dT%H-%M-%SZ") + "-" + (rand or secrets.token_hex(2))


def main(argv: List[str], env: Optional[Mapping[str, str]] = None) -> int:
    env = dict(os.environ if env is None else env)
    try:
        args = parse_args(argv)
    except UsageError as e:
        print(e, file=sys.stderr)
        return EXIT_USAGE
    try:
        return _run(args, env)
    except Refused as e:
        print(f"refused: {e.rule}")
        return EXIT_REFUSED
    except InvariantFailed as e:
        print(f"invariant failed: {e}")
        return EXIT_INVARIANT


def _run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    raise NotImplementedError(f"{args.command} is not wired yet")


def entry() -> None:
    sys.exit(main(sys.argv[1:]))
