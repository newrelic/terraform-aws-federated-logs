"""The Glue catalog and the engine that goes with it."""
from __future__ import annotations

from typing import Mapping, Optional

from .optimizer import GlueEngine

# pyarrow's default S3 connect timeout (about 3 s) is too short from a laptop on VPN.
_S3_TIMEOUTS = {"s3.connect-timeout": "30", "s3.request-timeout": "120"}


def glue_catalog_properties(region: str, catalog_id: Optional[str] = None) -> dict:
    props = {"type": "glue", "glue.region": region, "s3.region": region, **_S3_TIMEOUTS}
    if catalog_id:
        props["glue.id"] = catalog_id
    return props


def load_glue_catalog(region: str, catalog_id: Optional[str] = None, name: str = "glue"):
    from pyiceberg.catalog import load_catalog

    return load_catalog(name, **glue_catalog_properties(region, catalog_id))


def engine_for(props: Mapping[str, str]) -> GlueEngine:
    """A GlueEngine in the catalog's region and account."""
    import boto3

    region = props.get("glue.region") or props.get("region") or props.get("s3.region")
    session = boto3.Session(region_name=region)
    catalog_id = props.get("glue.id") or session.client("sts").get_caller_identity()["Account"]
    return GlueEngine(session.client("glue"), session.client("iam"), catalog_id=catalog_id)
