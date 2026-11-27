"""Glue job plumbing: the New Relic key secret and the environment built from job arguments."""
from __future__ import annotations


def read_secret(arn: str) -> str:
    import boto3

    region = arn.split(":")[3] if arn.startswith("arn:") else None
    return boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)["SecretString"]
