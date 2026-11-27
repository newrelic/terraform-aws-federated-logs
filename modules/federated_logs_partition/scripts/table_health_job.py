"""Glue Python Shell entry point for table_health. The package arrives through --extra-py-files."""
import shlex
import sys

from awsglue.utils import getResolvedOptions

import table_health.cli
from table_health.aws.glue_job import environment_from_job_arguments

args = getResolvedOptions(sys.argv, ["CLI"])
sys.exit(table_health.cli.main(shlex.split(args["CLI"]), environment_from_job_arguments()))
