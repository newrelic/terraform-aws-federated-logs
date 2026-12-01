"""Glue Python Shell entry for the dedupe race: race_dedupe.py or race_verify.py, run in-region.

From a laptop every S3 call took seconds, so each commit lost to the worker's 12-second cadence; the fix job
runs in-region, and so does this. --MODE race copies its output to s3://<OUT_BUCKET>/<OUT_PREFIX>/; --MODE
verify prints only (its guard blocks every write, the upload included).
"""
import os
import shlex
import sys
import tempfile

from awsglue.utils import getResolvedOptions

args = getResolvedOptions(sys.argv, ["MODE", "RACE_ARGS", "OUT_BUCKET", "OUT_PREFIX"])
argv = shlex.split(args["RACE_ARGS"])

if args["MODE"] == "verify":
    import race_verify

    sys.exit(race_verify.main(argv))

import boto3
import race_dedupe

out = tempfile.mkdtemp()
try:
    code = race_dedupe.main(argv + ["--out", out])
finally:
    s3 = boto3.client("s3")
    for root, _, files in os.walk(out):
        for name in files:
            path = os.path.join(root, name)
            s3.upload_file(path, args["OUT_BUCKET"], f"{args['OUT_PREFIX']}/{os.path.relpath(path, out)}")
sys.exit(code)
