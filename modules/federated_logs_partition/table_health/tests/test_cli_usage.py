from __future__ import annotations

import pytest

from table_health.cli import EXIT_USAGE, main


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["check"],
        ["check", "db.t", "--apply"],
        ["fix"],
        ["fix", "dedupe"],
        ["fix", "dedupe", "fed_logs"],
        ["fix", "dedupe", "db.t", "--max-rows", "5"],
        ["fix", "rearm", "db.t", "--max-rows", "5"],
        ["fix", "quarantine", "db.t", "--max-rows", "5"],
        ["fix", "quarantine", "db.t", "--apply"],
        ["fix", "quarantine", "db.t", "--apply", "--max-rows", "0"],
        ["fix", "quarantine", "db.t", "--apply", "--max-rows", "many"],
        ["fix", "restore", "db.t"],
        ["fix", "restore", "db.t", "--file", "x", "--max-rows", "5"],
        ["fix", "retype", "db.t"],
        ["check", "db.t", "--bogus"],
    ],
)
def test_usage_errors_exit_3(argv, capsys):
    assert main(argv, env={}) == EXIT_USAGE
    assert capsys.readouterr().err.strip()


def test_exit_codes_match_spec():
    from table_health import cli

    assert (cli.EXIT_OK, cli.EXIT_INVARIANT, cli.EXIT_REFUSED, cli.EXIT_USAGE) == (0, 1, 2, 3)
