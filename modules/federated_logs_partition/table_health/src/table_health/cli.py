"""Command line: argument parsing, exit codes, and wiring the catalog, engine and sinks to the commands."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from typing import Dict, List, Mapping, Optional, Tuple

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


def catalog_properties(env: Mapping[str, str]) -> Tuple[str, Dict[str, str]]:
    """The catalog name and properties from PYICEBERG_* variables, named the way pyiceberg names them.

    pyiceberg reads these from os.environ itself; parsing them here also covers the Glue job, which hands
    main() an environment built from its job arguments.
    """
    name = env.get("PYICEBERG_DEFAULT_CATALOG", "default")
    prefix = f"PYICEBERG_CATALOG__{name.upper()}__"
    props = {}
    for key, value in env.items():
        if key.startswith(prefix):
            props[key[len(prefix):].lower().replace("__", ".").replace("_", "-")] = value
    return name, props


def _engine(catalog):
    if type(catalog).__name__ != "GlueCatalog":
        return None
    from .aws.catalog import engine_for  # boto3 only when the catalog is Glue

    return engine_for(catalog.properties)


def report_store(env: Mapping[str, str], run_id: str, props: Mapping[str, str], *, local_default: bool):
    from .sinks.file import ReportStore

    if env.get("REPORT_BUCKET"):
        return ReportStore(f"s3://{env['REPORT_BUCKET']}/table-health/{run_id}", props)
    base = env.get("TABLE_HEALTH_REPORT_DIR") or ("." if local_default else None)
    return ReportStore(os.path.join(os.path.abspath(base), "table-health", run_id)) if base else None


def newrelic_sink(env: Mapping[str, str]):
    """The New Relic sink, when an account id and a key are configured. A key secret is read once, here."""
    account = env.get("NR_ACCOUNT_ID")
    if not account:
        return None
    key = env.get("NR_INSERT_KEY")
    if not key and env.get("NR_KEY_SECRET_ARN"):
        try:
            from .aws.glue_job import read_secret

            key = read_secret(env["NR_KEY_SECRET_ARN"])
        except Exception as e:
            print(f"New Relic key not read ({type(e).__name__}); no events this run", file=sys.stderr)
            return None
    if not key:
        return None
    from .sinks.newrelic import NewRelicSink

    return NewRelicSink(account, key, env.get("NR_REGION") or "US")


def _run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    from pyiceberg.catalog import load_catalog

    now = datetime.now(timezone.utc)
    run_id = new_run_id(now)
    name, props = catalog_properties(env)
    catalog = load_catalog(name, **props)
    engine = _engine(catalog)
    store = report_store(env, run_id, catalog.properties, local_default=args.command == "fix")
    if args.command == "check":
        return _check(args, env, catalog, engine, store, now, run_id)
    table = catalog.load_table(str(args.ref))
    print(f"run id     {run_id}\nreport     {store.root}")
    if args.action == "dedupe":
        from .fixes.dedupe import dedupe

        dedupe(table, args.ref, engine, store, apply=args.apply, now=now, run_id=run_id)
        return EXIT_OK
    if args.action == "rearm":
        from .fixes.rearm import rearm

        rearm(table, args.ref, engine, store, apply=args.apply, now=now, run_id=run_id)
        return EXIT_OK
    if args.action == "quarantine":
        from .fixes.quarantine import quarantine

        quarantine(table, args.ref, engine, store, apply=args.apply, max_rows=args.max_rows, now=now, run_id=run_id)
        return EXIT_OK
    if args.action == "restore":
        from .fixes.restore import restore

        restore(table, args.ref, args.file, store, apply=args.apply, now=now, run_id=run_id)
        return EXIT_OK
    raise AssertionError(f"unknown fix {args.action}")  # the parser allows only the four above


def _check(args, env, catalog, engine, store, now, run_id) -> int:
    from .checks import check
    from .sinks.file import FileSink
    from .sinks.stdout import StdoutSink

    if "." in args.target:
        refs = [TableRef.parse(args.target)]
    else:
        refs = [TableRef(args.target, ident[-1]) for ident in sorted(catalog.list_tables(args.target))]
    from .fixes.rearm import sigterm_as_interrupt

    sinks = [] if args.json else [StdoutSink()]
    if store is not None:
        sinks.append(FileSink(store))
    nr = newrelic_sink(env)
    if nr is not None:
        sinks.append(nr)
    reports, errors = [], 0

    def emit(report):
        nonlocal errors
        for sink in list(sinks):
            try:
                sink.emit(report)
            except Exception as e:  # one failing sink must not stop the others; drop it after its first error
                print(f"error: report sink {type(sink).__name__} failed: {type(e).__name__}: {e}", file=sys.stderr)
                sinks.remove(sink)
                errors += 1

    try:
        with sigterm_as_interrupt():
            for ref in refs:
                try:
                    table = catalog.load_table(str(ref))
                    report = check(table, ref, engine, deep=args.deep, now=now, setup=env.get("SETUP", ""),
                                   run_id=run_id)
                except Exception as e:  # one broken table must not hide the rest of the database
                    print(f"error: {ref}: {type(e).__name__}: {e}", file=sys.stderr)
                    errors += 1
                    continue
                reports.append(report)
                emit(report)
    except KeyboardInterrupt as e:  # SIGTERM from a job timeout or stop: report what was checked
        print(f"error: interrupted ({e}) after {len(reports)} of {len(refs)} tables", file=sys.stderr)
        errors += 1
    finally:
        for sink in sinks:
            try:
                getattr(sink, "close", lambda: None)()
            except Exception as e:
                print(f"error: report sink {type(sink).__name__} failed: {type(e).__name__}: {e}", file=sys.stderr)
                errors += 1
    if args.json:
        print(json.dumps([r.to_json() for r in reports], indent=2))
    return EXIT_INVARIANT if errors else EXIT_OK


def entry() -> None:
    sys.exit(main(sys.argv[1:]))
