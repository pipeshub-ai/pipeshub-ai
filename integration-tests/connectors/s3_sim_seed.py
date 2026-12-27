"""The objects the s3 suite needs in connectors-simulator's s3 source, beyond its fixture file.

The simulator starts with no generated buckets and loads s3-sim/fixtures.yaml (next to
the s3-sim compose file): the suite's AWS account, key, role and buckets, and the
cloudflare_r2 suite's R2 buckets. The s3 suite's fixtures call ``seed_aws`` before its
first test to upload the lifecycle corpus; it is idempotent. integration-tests/unit/
test_s3_sim_env.py keeps the names here, the fixture file and connectors/s3_sim.env in step.

What the s3 suite needs (integration-tests/connectors/s3/):

  * every file: a key that lists its buckets and reads and writes the shared test
    bucket (RESOURCE_NAME in helper/connector_lifecycle.py).
  * s3_bucket_filter_integration_test.py: a second bucket the key can write.
  * s3_setup_test.py and s3_shared_account_test.py: a bucket the key can list but is
    refused on (DENIED_BUCKET).
  * s3_lifecycle_test.py: a readable bucket with files in two batches a second apart,
    in another region, older than the sync's start (CORPUS_BUCKET).
"""

from __future__ import annotations

import time
from typing import Any

import boto3
import requests
from botocore.config import Config

REGION = "us-east-1"
MAIN_BUCKET = "pipeshub-integration-tests"
SECOND_BUCKET = "pipeshub-integration-tests-2"
DENIED_BUCKET = "pipeshub-it-denied"
CORPUS_BUCKET = "pipeshub-it-corpus"
CORPUS_REGION = "eu-west-1"
CORPUS_OBJECTS = 120
# TC-LIFE-001 resumes from a checkpoint and refuses objects newer than the sync's start, so the corpus is dated back.
CORPUS_LAST_MODIFIED = "2026-01-01T00:00:00Z"


def corpus_keys() -> list[str]:
    return [f"corpus/batch-{1 if i <= CORPUS_OBJECTS // 2 else 2}/doc-{i:03d}.txt" for i in range(1, CORPUS_OBJECTS + 1)]


def _client(endpoint: str, key: str, secret: str, region: str) -> Any:  # noqa: ANN401
    return boto3.client(
        "s3", endpoint_url=endpoint, region_name=region, aws_access_key_id=key, aws_secret_access_key=secret,
        config=Config(s3={"addressing_style": "path"}, request_checksum_calculation="when_required"),
    )


def seed_aws(endpoint: str, key: str, secret: str) -> None:
    corpus = _client(endpoint, key, secret, CORPUS_REGION)
    if corpus.list_objects_v2(Bucket=CORPUS_BUCKET, MaxKeys=1)["KeyCount"]:
        return
    for i, name in enumerate(corpus_keys()):
        if i == CORPUS_OBJECTS // 2:
            time.sleep(1.1)  # LastModified has one-second precision: the second batch is newer
        corpus.put_object(Bucket=CORPUS_BUCKET, Key=name, ContentType="text/plain",
                          Body=f"S3 simulator corpus document {name}.\n".encode())
    resp = requests.post(f"{endpoint}/_sim/s3/ops", timeout=30, json=[{
        "op": "set_last_modified", "bucket": CORPUS_BUCKET, "prefix": "corpus/", "last_modified": CORPUS_LAST_MODIFIED,
    }])
    resp.raise_for_status()
