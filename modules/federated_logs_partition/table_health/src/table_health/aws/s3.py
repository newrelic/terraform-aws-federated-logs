"""S3 location helpers. Object reads and writes go through pyiceberg's FileIO, so none of them live here."""
from __future__ import annotations

from typing import Tuple


def split_s3(location: str) -> Tuple[str, str]:
    scheme, sep, rest = location.partition("://")
    if not sep or scheme not in ("s3", "s3a", "s3n"):
        raise ValueError(f"not an S3 location: {location!r}")
    bucket, _, key = rest.partition("/")
    return bucket, key.strip("/")


def s3_object_arn(location: str) -> str:
    """The ARN that covers every object under a table location."""
    bucket, key = split_s3(location)
    return f"arn:aws:s3:::{bucket}/{key}/*" if key else f"arn:aws:s3:::{bucket}/*"


def bucket_root(location: str) -> str:
    return "s3://" + split_s3(location)[0]
