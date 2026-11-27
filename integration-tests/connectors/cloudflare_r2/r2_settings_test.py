# pyright: ignore-file

"""What the Cloudflare R2 connector adds to the S3 sync: its settings, keys and tokens.

The admin gives an account ID and, for a bucket made in a jurisdiction, that jurisdiction; the connector
derives the address from them and never takes one. R2 answers a wrong key with 403, and its tokens are not
AWS IAM policies, so the connector rewords the S3 hints it inherits.

  TC-R2-001  A malformed account ID is refused with what it must look like; the secret is not echoed
  TC-R2-002  An unknown jurisdiction is refused, naming the ones there are
  TC-R2-003  A wrong secret is refused with a reason naming the Secret Key, and no token or IAM advice
  TC-R2-004  An unknown access key is refused with a reason naming the Access Key
  TC-R2-005  Jurisdiction EU (account ID as pasted, in capitals with spaces): the connector reaches the EU
             host, syncs the bucket only that namespace holds, links to the EU dashboard and streams the file
  TC-R2-006  A token scoped to one of the chosen buckets connects, syncs that one, and names the other
  TC-R2-007  A token that can read none of the chosen buckets is told which token works, not which IAM policy
  TC-R2-008  The sync's notice for the bucket it skipped speaks of the R2 token too (known bug: strict xfail)

TC-R2-006 to -008 make a token with MinIO's admin tools, so they run against the simulator only.
"""

import logging
import os
import subprocess
import time
import uuid
from typing import Any
from urllib.parse import quote

import pytest
import pytest_asyncio
from connectors.cloudflare_r2.conftest import (
    CONNECTOR_TYPE,
    SIM_CONTAINER,
    dashboard_buckets_url,
    r2_account,
    r2_bucket,
    r2_eu_bucket,
    r2_second_bucket,
    requires_sim,
)
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from connectors.cloudflare_r2.r2_sync import config_for, wait_for_sync
from helper.graph_provider import GraphProviderProtocol
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

logger = logging.getLogger("cloudflare-r2-settings-test")

# The R2 connector's replacement for the S3 base class's IAM hints (connectors/sources/cloudflare_r2/connector.py).
TOKEN_HINT = "An Admin Read only token can do both."


def _enable(client: PipeshubClient, cid: str):
    return client.request("POST", f"/api/v1/connectors/{cid}/toggle", json={"type": "sync"})


def _refused(client: PipeshubClient, name: str, config: dict, *, secret: str) -> str:
    """Create a connector with these settings, try to enable it, and return the refusal's text."""
    cid = client.create_connector(CONNECTOR_TYPE, f"{name}-{uuid.uuid4().hex[:8]}", config=config).connector_id
    try:
        resp = _enable(client, cid)
        assert resp.status_code == 400, f"enable must be refused; got HTTP {resp.status_code}: {resp.text[:300]}"
        assert secret not in resp.text, "the refusal must not echo the secret key"
        saved = client.request("GET", f"/api/v1/connectors/{cid}/config")
        assert saved.status_code == 200, saved.text[:300]
        assert secret not in saved.text, "the secret key must not be returned"
        return resp.text
    finally:
        client.delete_connector(cid)


def _mc(*args: str, stdin: str | None = None) -> str:
    """mc in the simulator's MinIO container; skip locally and fail in CI when it cannot be reached."""
    alias = ["mc", "alias", "set", "it", "http://localhost:9000", os.environ["R2_ACCESS_KEY_ID"], os.environ["R2_SECRET_ACCESS_KEY"]]
    try:
        subprocess.run(["docker", "exec", SIM_CONTAINER, *alias], check=True, capture_output=True, timeout=60)
        done = subprocess.run(
            ["docker", "exec", "-i", SIM_CONTAINER, *args], input=stdin, check=True, capture_output=True, timeout=60, text=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        if os.getenv("CI"):
            raise
        pytest.skip(f"mc in {SIM_CONTAINER} not reachable (set R2_SIM_CONTAINER): {e}")
    return done.stdout


class _BucketToken:
    """An access key pair that may list and read one bucket, like an R2 token scoped to it (Object Read only)."""

    def __init__(self, bucket: str) -> None:
        self.access_key, self.secret_key = f"it-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
        self.policy = f"it-r2-{uuid.uuid4().hex[:8]}"
        self.statement = (
            '{"Version":"2012-10-17","Statement":['
            f'{{"Effect":"Allow","Action":["s3:ListBucket"],"Resource":["arn:aws:s3:::{bucket}"]}},'
            f'{{"Effect":"Allow","Action":["s3:GetObject"],"Resource":["arn:aws:s3:::{bucket}/*"]}}]}}'
        )

    def __enter__(self) -> "_BucketToken":
        _mc("mc", "admin", "user", "add", "it", self.access_key, self.secret_key)
        _mc("sh", "-c", f"cat > /tmp/{self.policy}.json", stdin=self.statement)
        _mc("mc", "admin", "policy", "create", "it", self.policy, f"/tmp/{self.policy}.json")
        _mc("mc", "admin", "policy", "attach", "it", self.policy, "--user", self.access_key)
        return self

    def __exit__(self, *_: object) -> None:
        _mc("mc", "admin", "user", "remove", "it", self.access_key)
        _mc("mc", "admin", "policy", "remove", "it", self.policy)
        _mc("rm", "-f", f"/tmp/{self.policy}.json")


def _notice(client: PipeshubClient, title: str) -> str:
    """The message of the newest notification with this title, waiting a little for it to arrive.

    A missing notification raises TimeoutError, not AssertionError, so TC-R2-008's expected failure cannot
    stand in for it.
    """
    deadline = time.monotonic() + 60
    while True:
        notices = client.request("GET", "/api/v1/notifications", params={"limit": 100}).json().get("notifications", [])
        for notice in notices:
            if notice.get("title") == title:
                return notice.get("message", "")
        if time.monotonic() > deadline:
            raise TimeoutError(f"no notification {title!r}; newest: {[n.get('title') for n in notices][:10]}")
        time.sleep(3)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def scoped_token_sync(r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol):
    """A team connector choosing two buckets, with a token that may read only the first, after its first sync."""
    requires_sim("A token scoped to one bucket")
    readable, locked = r2_bucket(), r2_second_bucket()
    prefix = f"it-token-{uuid.uuid4().hex[:8]}/"
    keys = {readable: f"{prefix}open.txt", locked: f"{prefix}payroll.txt"}
    for bucket, key in keys.items():
        r2_storage.upload_object(bucket, key, key.encode())
    cid = None
    try:
        with _BucketToken(readable) as token:
            name = f"r2-scoped-{uuid.uuid4().hex[:8]}"
            config = config_for(prefix, buckets=[readable, locked], accessKey=token.access_key, secretKey=token.secret_key)
            cid = pipeshub_client.create_connector(CONNECTOR_TYPE, name, scope="team", config=config).connector_id
            started = int(time.time() * 1000)
            resp = _enable(pipeshub_client, cid)
            assert resp.status_code == 200, f"a token that reads one chosen bucket must connect; got {resp.status_code}: {resp.text[:300]}"
            finished = wait_for_sync(pipeshub_client, cid, started)
            yield {"connector_id": cid, "name": name, "readable": readable, "locked": locked, "keys": keys, "finished": finished}
    finally:
        try:
            if cid:
                pipeshub_client.delete_connector(cid)
                await graph_provider.assert_connector_graph_fully_cleaned(cid, timeout=300)
        finally:
            for bucket, key in keys.items():
                r2_storage.delete_object(bucket, key)


@pytest.mark.integration
@pytest.mark.cloudflare_r2
@pytest.mark.asyncio(loop_scope="session")
class TestCloudflareR2Settings:
    @pytest.mark.parametrize(
        "account",
        [
            "not-an-account",
            # One character short: a copy that lost its last character.
            "0123456789abcdef0123456789abcde",
            # The account's dashboard URL instead of its ID.
            "https://dash.cloudflare.com/0123456789abcdef0123456789abcdef",
        ],
    )
    async def test_tc_r2_001_a_malformed_account_id_is_refused(
        self, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient, account: str,
    ) -> None:
        secret = os.environ["R2_SECRET_ACCESS_KEY"]
        text = _refused(pipeshub_client, "r2-bad-account", config_for("it-unused/", accountId=account), secret=secret)
        assert "32 hexadecimal characters" in text, f"the refusal must say what an account ID looks like; body: {text[:300]}"

    async def test_tc_r2_002_an_unknown_jurisdiction_is_refused(
        self, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient,
    ) -> None:
        secret = os.environ["R2_SECRET_ACCESS_KEY"]
        text = _refused(pipeshub_client, "r2-bad-jurisdiction", config_for("it-unused/", jurisdiction="mars"), secret=secret)
        assert "jurisdiction must be one of: eu, fedramp, us" in text, f"body: {text[:300]}"

    async def test_tc_r2_003_a_wrong_secret_names_the_secret_key(
        self, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient,
    ) -> None:
        wrong = "not-the-secret-" + uuid.uuid4().hex
        text = _refused(pipeshub_client, "r2-bad-secret", config_for("it-unused/", secretKey=wrong), secret=wrong)
        assert "SignatureDoesNotMatch" in text and "check the Secret Key" in text, f"body: {text[:400]}"
        # R2 answers 403 to a wrong key, as to a missing permission; the key is what to fix, not the token.
        assert TOKEN_HINT not in text, f"a wrong secret must not be told to change the token's permissions: {text[:400]}"
        assert "arn:aws" not in text and "s3:" not in text, f"an R2 token has no IAM policy: {text[:400]}"

    async def test_tc_r2_004_an_unknown_access_key_names_the_access_key(
        self, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient,
    ) -> None:
        secret = os.environ["R2_SECRET_ACCESS_KEY"]
        unknown = "0" * 24 + uuid.uuid4().hex[:8]
        text = _refused(pipeshub_client, "r2-bad-key", config_for("it-unused/", accessKey=unknown), secret=secret)
        assert "InvalidAccessKeyId" in text and "check the Access Key" in text, f"body: {text[:400]}"
        assert TOKEN_HINT not in text and "arn:aws" not in text, f"body: {text[:400]}"

    async def test_tc_r2_005_the_eu_jurisdiction_reaches_the_eu_host(
        self, r2_eu_storage: R2StorageHelper, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    ) -> None:
        bucket, prefix = r2_eu_bucket(), f"it-eu-{uuid.uuid4().hex[:8]}/"
        key = f"{prefix}Rapport annuel #3.txt"
        body = f"Stored in the EU jurisdiction, {prefix}".encode()
        r2_eu_storage.upload_object(bucket, key, body, content_type="text/plain")
        # As an admin may paste it: capitals and surrounding spaces, for both values.
        config = config_for(prefix, jurisdiction="EU", accountId=f" {r2_account().upper()} ")
        # No bucket filter: the listing itself must come from the EU host.
        del config["filters"]["sync"]["values"]["buckets"]
        cid = None
        try:
            started = int(time.time() * 1000)
            cid = pipeshub_client.create_connector(CONNECTOR_TYPE, f"r2-eu-{uuid.uuid4().hex[:8]}", config=config).connector_id
            resp = _enable(pipeshub_client, cid)
            assert resp.status_code == 200, f"enable: HTTP {resp.status_code}: {resp.text[:300]}"
            finished = wait_for_sync(pipeshub_client, cid, started)
            assert finished.get("lastSyncOutcome") == "succeeded", finished

            # The bucket exists only in the EU namespace, so syncing it shows which host answered.
            groups = set(await graph_provider.fetch_record_group_names(cid))
            assert bucket in groups, f"the EU bucket was not listed: {sorted(groups)}"
            assert not {r2_bucket(), r2_second_bucket()} & groups, f"the EU host listed default-jurisdiction buckets: {sorted(groups)}"
            record = await graph_provider.get_record_by_external_id(cid, f"{bucket}/{key}")
            assert record is not None, f"{bucket}/{key} was not synced"
            expected = f"{dashboard_buckets_url('eu')}/{quote(bucket, safe='')}/objects/{quote(key, safe='')}/details"
            assert record.weburl == expected, f"link {record.weburl!r}, expected {expected!r}"

            streamed = pipeshub_client.stream_record(record.id)
            assert streamed.status_code == 200, f"stream failed: HTTP {streamed.status_code}: {streamed.text[:300]}"
            assert streamed.content == body
        finally:
            try:
                if cid:
                    pipeshub_client.delete_connector(cid)
                    await graph_provider.assert_connector_graph_fully_cleaned(cid, timeout=300)
            finally:
                r2_eu_storage.delete_object(bucket, key)

    async def test_tc_r2_006_a_token_scoped_to_one_bucket_syncs_it_and_names_the_other(
        self, scoped_token_sync: dict[str, Any], pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    ) -> None:
        state = scoped_token_sync
        cid, readable, locked = state["connector_id"], state["readable"], state["locked"]
        assert state["finished"].get("lastSyncOutcome") == "succeeded", state["finished"]
        record = await graph_provider.get_record_by_external_id(cid, f"{readable}/{state['keys'][readable]}")
        assert record is not None
        assert pipeshub_client.stream_record(record.id).content == state["keys"][readable].encode()
        assert await graph_provider.get_record_by_external_id(cid, f"{locked}/{state['keys'][locked]}") is None
        # The connection test's warning: the bucket, and the R2 token rather than an IAM policy.
        warned = _notice(pipeshub_client, f"{state['name']}: Some buckets cannot be read")
        assert f"bucket '{locked}'" in warned and "can list buckets and read objects" in warned, warned
        assert "arn:aws" not in warned and "s3:" not in warned, warned

    async def test_tc_r2_007_a_token_that_reads_no_chosen_bucket_is_told_which_token_works(
        self, r2_storage: R2StorageHelper, pipeshub_client: PipeshubClient,
    ) -> None:
        requires_sim("TC-R2-007")
        with _BucketToken(r2_bucket()) as token:
            config = config_for("it-unused/", buckets=[r2_second_bucket()], accessKey=token.access_key, secretKey=token.secret_key)
            text = _refused(pipeshub_client, "r2-no-bucket", config, secret=token.secret_key)
        assert f"bucket '{r2_second_bucket()}'" in text and "AccessDenied" in text, f"body: {text[:400]}"
        assert "can list buckets and read objects" in text and TOKEN_HINT in text, f"body: {text[:400]}"
        assert "arn:aws" not in text and "s3:" not in text, f"an R2 token has no IAM policy: {text[:400]}"

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="CloudflareR2Connector rewords the access test's hints but not the sync's own notice for a skipped "
        "bucket (S3CompatibleBaseConnector._report_bucket_problems): it still says 'Give the key s3:ListBucket and "
        "s3:GetObject on them', an AWS IAM policy that an R2 token does not have",
    )
    async def test_tc_r2_008_the_skipped_bucket_notice_speaks_of_the_r2_token(
        self, scoped_token_sync: dict[str, Any], pipeshub_client: PipeshubClient,
    ) -> None:
        skipped = _notice(pipeshub_client, f"{scoped_token_sync['name']}: Buckets skipped: access denied")
        if scoped_token_sync["locked"] not in skipped:
            pytest.fail(f"the notice does not name the skipped bucket: {skipped}")
        assert "s3:" not in skipped, f"the notice asks an R2 admin for an AWS IAM policy: {skipped}"
