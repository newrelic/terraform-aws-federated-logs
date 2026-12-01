"""Run `table-health check` against a table someone else owns, with every write blocked in-process.

`check` writes nothing when no report bucket, report directory or New Relic account is set. This guard
makes that a hard stop: any AWS call that is not a read, and any Iceberg file write or delete, raises.

    cred aws logging-sandbox -- .venv-pinned/bin/python -I tests/sandbox/readonly_check.py <db>[.<table>] [--deep]
"""
import os
import sys
import time

READ_PREFIXES = ("Get", "List", "Describe", "Head", "Search", "BatchGet", "SimulatePrincipalPolicy")


def guard() -> None:
    import botocore.client
    from pyiceberg.io import pyarrow as pa_io

    call = botocore.client.BaseClient._make_api_call

    def read_only_call(self, operation_name, api_params):
        if not operation_name.startswith(READ_PREFIXES):
            raise PermissionError(f"readonly_check: blocked AWS call {operation_name}")
        return call(self, operation_name, api_params)

    def blocked(name):
        def refuse(self, *args, **kwargs):
            raise PermissionError(f"readonly_check: blocked file {name}")
        return refuse

    botocore.client.BaseClient._make_api_call = read_only_call
    pa_io.PyArrowFileIO.new_output = blocked("write")
    pa_io.PyArrowFileIO.delete = blocked("delete")


def main(argv) -> int:
    for key in ("REPORT_BUCKET", "TABLE_HEALTH_REPORT_DIR", "NR_ACCOUNT_ID", "NR_INSERT_KEY", "NR_KEY_SECRET_ARN"):
        os.environ.pop(key, None)
    guard()
    from table_health.aws.glue_job import environment_from_job_arguments
    from table_health.cli import main as cli_main

    env = environment_from_job_arguments([sys.argv[0]], os.environ)
    started = time.monotonic()
    code = cli_main(["check", *argv], env)
    print(f"readonly_check: exit {code} after {time.monotonic() - started:.1f} s", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
