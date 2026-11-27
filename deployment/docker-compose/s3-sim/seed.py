"""The AWS account the S3 integration suite runs against in the simulator.

server.py loads it into moto at start, while moto still answers every request
without checking signatures, and only then turns IAM authentication on. Every
name, key and object here is fixed, so a run sees the same account every time;
integration-tests/connectors/s3_sim.env hands the same values to the test process
(integration-tests/unit/test_s3_sim_env.py keeps the two in step).

What the suite needs from the account, by test file (integration-tests/connectors/s3/):

  * every file: a key that lists its buckets and reads and writes the shared test
    bucket (RESOURCE_NAME in helper/connector_lifecycle.py); tests upload their
    own objects into a run folder and never create buckets.
  * s3_bucket_filter_integration_test.py: a second bucket the key can write
    (S3_SECOND_TEST_BUCKET).
  * s3_assume_role_test.py: a role the key may assume, gated on an external ID
    (S3_ROLE_ARN, S3_EXTERNAL_ID) and allowed to read the buckets.
  * s3_setup_test.py and s3_shared_account_test.py: a bucket the key can list but
    is refused on (S3_UNREADABLE_BUCKET), so Enable is refused naming
    s3:ListBucket, and a sync of every bucket skips it with one notice.
  * s3_lifecycle_test.py: a readable bucket with files whose LastModified spans
    more than one second (TC-LIFE-001 checks that re-enable resumes from the
    checkpoint) and enough of them that a full sync is still running when
    TC-LIFE-004 looks for it. The corpus bucket also lives in another region, so
    GetBucketLocation and region-specific presigning see a non-default region.
  * s3_shared_account_test.py TC-SHARED-006 wants three buckets sharing a name
    prefix; every bucket here starts with "pipeshub-". (It skips in the simulator
    anyway: moto returns no ListBuckets ContinuationToken.)
"""

from __future__ import annotations

import json
import os
import time

import boto3
from botocore.config import Config

ACCOUNT_ID = "123456789012"  # moto's default account: keys moto does not know map to it

USER_NAME = "pipeshub-it-s3"
ACCESS_KEY_ID = "AKIAPSHSIMS3ITUSER01"
SECRET_ACCESS_KEY = "pipeshub-s3-sim-secret-key-not-a-real-one"

ROLE_NAME = "pipeshub-it-s3-reader"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT_ID}:role/{ROLE_NAME}"
EXTERNAL_ID = "pipeshub-it-s3-external-id"

REGION = "us-east-1"
MAIN_BUCKET = "pipeshub-integration-tests"
SECOND_BUCKET = "pipeshub-integration-tests-2"
DENIED_BUCKET = "pipeshub-it-denied"
CORPUS_BUCKET = "pipeshub-it-corpus"
CORPUS_REGION = "eu-west-1"

# Small text files: two connectors sync and index all of them (TC-SHARED-*, TC-LIFE-*).
# Tune with S3_SIM_CORPUS_OBJECTS if TC-LIFE-004 finds the full sync already finished.
CORPUS_OBJECTS = int(os.getenv("S3_SIM_CORPUS_OBJECTS", "120"))


def _arn(bucket: str) -> list[str]:
    return [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"]


USER_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": "s3:*", "Resource": "*"},
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": ROLE_ARN},
        # Listed by ListBuckets (that is account-wide) but refused on everything else.
        {"Effect": "Deny", "Action": "s3:*", "Resource": _arn(DENIED_BUCKET)},
    ],
}

ROLE_TRUST_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"AWS": f"arn:aws:iam::{ACCOUNT_ID}:user/{USER_NAME}"},
            "Action": "sts:AssumeRole",
            "Condition": {"StringEquals": {"sts:ExternalId": EXTERNAL_ID}},
        }
    ],
}

# What the connector's banner asks a role for: read-only.
ROLE_POLICY = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": ["s3:ListAllMyBuckets", "s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"],
            "Resource": "*",
        },
        {"Effect": "Deny", "Action": "s3:*", "Resource": _arn(DENIED_BUCKET)},
    ],
}


def corpus_keys() -> list[str]:
    """The corpus objects, in upload order: two batches, a second apart."""
    return [f"corpus/batch-{1 if i <= CORPUS_OBJECTS // 2 else 2}/doc-{i:03d}.txt" for i in range(1, CORPUS_OBJECTS + 1)]


def corpus_body(key: str) -> bytes:
    n = int(key.rsplit("-", 1)[1].split(".")[0])
    return (
        f"S3 simulator corpus document {n:03d}.\n"
        f"Object {key} of bucket {CORPUS_BUCKET}, region {CORPUS_REGION}.\n"
        "It exists so the S3 lifecycle tests have a readable bucket with files to sync.\n"
    ).encode()


def seed(endpoint_url: str) -> None:
    """Create the account. Runs while moto still skips authentication, so any key signs."""

    def client(service: str, region: str = REGION):  # noqa: ANN202 - boto3 clients have no public type
        return boto3.client(
            service,
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id="seed",
            aws_secret_access_key="seed",
            config=Config(s3={"addressing_style": "path"}),
        )

    iam = client("iam")
    iam.create_user(UserName=USER_NAME)
    iam.put_user_policy(UserName=USER_NAME, PolicyName="pipeshub-it-s3", PolicyDocument=json.dumps(USER_POLICY))
    # moto makes up the key; server.py swaps it for ACCESS_KEY_ID / SECRET_ACCESS_KEY.
    iam.create_access_key(UserName=USER_NAME)
    iam.create_role(RoleName=ROLE_NAME, AssumeRolePolicyDocument=json.dumps(ROLE_TRUST_POLICY))
    iam.put_role_policy(RoleName=ROLE_NAME, PolicyName="pipeshub-it-s3-read", PolicyDocument=json.dumps(ROLE_POLICY))

    s3 = client("s3")
    # ListBuckets answers in creation order in moto and by name in AWS: create them by name.
    for bucket in sorted([MAIN_BUCKET, SECOND_BUCKET, DENIED_BUCKET, CORPUS_BUCKET]):
        if bucket == CORPUS_BUCKET:
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": CORPUS_REGION})
        else:
            s3.create_bucket(Bucket=bucket)

    s3.put_object(Bucket=DENIED_BUCKET, Key="restricted/readme.txt", Body=b"The suite's key is refused on this bucket.\n")

    keys = corpus_keys()
    half = CORPUS_OBJECTS // 2
    for i, key in enumerate(keys):
        if i == half:
            # LastModified has one-second precision: the second batch is newer than the first.
            time.sleep(1.1)
        s3.put_object(Bucket=CORPUS_BUCKET, Key=key, Body=corpus_body(key), ContentType="text/plain")
