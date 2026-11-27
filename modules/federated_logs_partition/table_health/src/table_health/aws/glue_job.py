"""Glue job plumbing: the environment built from job arguments, and the New Relic key secret."""
from __future__ import annotations

import os
import sys
from typing import Dict, List, Mapping, Optional

# Job arguments that become environment entries for cli.main. Empty values mean "not configured".
JOB_KEYS = ("SETUP", "REPORT_BUCKET", "NR_KEY_SECRET_ARN", "NR_ACCOUNT_ID", "NR_REGION")


def job_arguments(argv: List[str]) -> Dict[str, str]:
    """Glue passes arguments as `--KEY value` pairs."""
    out: Dict[str, str] = {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("--"):
            key, sep, value = token[2:].partition("=")
            if not sep and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                value = argv[i + 1]
                i += 1
            out[key] = value
        i += 1
    return out


def environment_from_job_arguments(argv: Optional[List[str]] = None,
                                   environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    env = dict(environ)
    args = job_arguments(argv[1:])
    for key in JOB_KEYS:
        if args.get(key):
            env[key] = args[key]
    env["PYICEBERG_DEFAULT_CATALOG"] = "glue"
    env["PYICEBERG_CATALOG__GLUE__TYPE"] = "glue"
    # pyarrow's default S3 connect timeout (about 3 s) is short for large manifests.
    env["PYICEBERG_CATALOG__GLUE__S3__CONNECT_TIMEOUT"] = "30"
    env["PYICEBERG_CATALOG__GLUE__S3__REQUEST_TIMEOUT"] = "120"
    region = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION")
    if region:
        env["PYICEBERG_CATALOG__GLUE__GLUE__REGION"] = region
        env["PYICEBERG_CATALOG__GLUE__S3__REGION"] = region
    return env


def read_secret(arn: str) -> str:
    import boto3

    region = arn.split(":")[3] if arn.startswith("arn:") else None
    return boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)["SecretString"]
