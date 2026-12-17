# pyright: ignore-file

"""Cloudflare R2 storage helper.

R2 speaks the S3 API, so the operations the lifecycle helpers need come from
``S3StorageHelper``. What differs is how the client signs and what R2 lacks:

* every request is signed for region ``auto``, which R2 requires and the
  simulator enforces;
* path-style addressing, as the connector uses: one host name per account;
* checksum headers only where an operation requires them, as the connector sends
  (R2's API reference does not list the CRC headers botocore adds by default);
* no object versions: R2 answers NotImplemented to ListObjectVersions, so
  clearing deletes current objects only.
"""

from __future__ import annotations

import boto3
from botocore.config import Config
from connectors.s3.s3_storage_helper import S3StorageHelper
from helper.run_folder import require_run_folder

R2_REGION = "auto"


class R2StorageHelper(S3StorageHelper):
    """S3StorageHelper pointed at one R2 jurisdiction of an account (or its simulator)."""

    def __init__(self, access_key: str, secret_key: str, endpoint_url: str, host: str | None = None) -> None:
        """``host``: the R2 host name to sign and send when ``endpoint_url`` is the simulator's published port."""
        self._region = R2_REGION
        self.endpoint_url = endpoint_url
        self._client = boto3.client(
            "s3",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            endpoint_url=endpoint_url,
            region_name=R2_REGION,
            config=Config(
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )
        if host:
            # The simulator reads the account and jurisdiction from the host name; botocore signs a Host header
            # it finds instead of the endpoint's.
            self._client.meta.events.register("before-sign.s3", lambda request, **_: request.headers.__setitem__("Host", host))

    def clear_objects(self, bucket: str, prefix: str) -> None:
        """Delete everything under this run's folder, and nothing else."""
        self._clear_objects_current_only(bucket, require_run_folder(prefix))

    def read_object(self, bucket: str, key: str) -> bytes:
        return self._client.get_object(Bucket=bucket, Key=key)["Body"].read()
