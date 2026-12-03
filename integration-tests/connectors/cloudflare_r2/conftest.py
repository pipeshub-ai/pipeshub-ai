# pyright: ignore-file

"""Cloudflare R2 connector fixtures.

The connector builds its address from the account ID and jurisdiction, always
https://<account>[.<jurisdiction>].r2.cloudflarestorage.com, so the suite runs in
one of two ways, chosen by R2_SIM_ENDPOINT:

* Simulator (CI): connectors/cloudflare_r2_sim.env, with
  deployment/docker-compose/integration/docker-compose.integration.r2-sim.yml in the stack.
  The connector, inside the compose network, reaches MinIO under the account's
  R2 host names through a TLS front; the test process seeds and clears the same
  buckets on MinIO's published ports. Nothing here is a real credential.
* A real Cloudflare account, when R2_SIM_ENDPOINT is unset: R2_ACCOUNT_ID,
  R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY of an Admin Read & Write token (the
  suite writes its own objects), and the pre-made buckets R2_TEST_BUCKET and
  R2_SECOND_TEST_BUCKET, plus R2_EU_TEST_BUCKET in the EU jurisdiction for the
  jurisdiction test. Tests that need to change a token's permissions run only
  against the simulator.
"""

import os
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from connector_lifecycle import constructor, destructor
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from helper.graph_provider import GraphProviderProtocol
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

CONNECTOR_TYPE = "Cloudflare R2"
DASHBOARD_URL = "https://dash.cloudflare.com"
# The simulator's MinIO, for `mc admin` (users and policies have no S3 API). CI runs compose without a
# project name, so its container is docker-compose-r2-minio-1.
SIM_CONTAINER = os.getenv("R2_SIM_CONTAINER", "docker-compose-r2-minio-1")


def sim_mode() -> bool:
    return bool(os.getenv("R2_SIM_ENDPOINT"))


def r2_account() -> str:
    return os.getenv("R2_ACCOUNT_ID", "")


def r2_bucket() -> str:
    return os.getenv("R2_TEST_BUCKET", "pipeshub-r2-test")


def r2_second_bucket() -> str:
    return os.getenv("R2_SECOND_TEST_BUCKET", "pipeshub-r2-test-2")


def r2_eu_bucket() -> str:
    """The bucket in the EU jurisdiction; empty when a real account has none configured."""
    return os.getenv("R2_EU_TEST_BUCKET", "pipeshub-r2-test-eu" if sim_mode() else "")


def _unavailable(reason: str) -> None:
    """A source that is not reachable: skip locally, fail in CI.

    Skipping on any exception turns a broken stack into a green run. CI brings
    the simulator up itself, so if it is not reachable there, that is a result
    and not a reason to report success.
    """
    if os.getenv("CI"):
        pytest.fail(reason)
    pytest.skip(reason)


def requires_sim(what: str) -> None:
    if not sim_mode():
        pytest.skip(f"{what} needs the R2 simulator (R2_SIM_ENDPOINT): it changes a token's permissions")


def dashboard_buckets_url(jurisdiction: str | None = None) -> str:
    """Where the connector's links point: the account's buckets in the Cloudflare dashboard."""
    return f"{DASHBOARD_URL}/{r2_account()}/r2/{jurisdiction or 'default'}/buckets"


def r2_connector_config(jurisdiction: str | None = None, **auth: Any) -> dict[str, Any]:
    """The connector's settings. It derives its address from these; the simulator answers under that address."""
    settings: dict[str, Any] = {
        "accountId": r2_account(),
        "accessKey": os.getenv("R2_ACCESS_KEY_ID", ""),
        "secretKey": os.getenv("R2_SECRET_ACCESS_KEY", ""),
    }
    if jurisdiction:
        settings["jurisdiction"] = jurisdiction
    settings.update(auth)
    return {"auth": settings}


def _storage_endpoint(jurisdiction: str | None) -> str:
    if sim_mode():
        if jurisdiction:
            return os.environ["R2_SIM_EU_ENDPOINT"]
        return os.environ["R2_SIM_ENDPOINT"]
    host = f"{r2_account()}.{jurisdiction}" if jurisdiction else r2_account()
    return f"https://{host}.r2.cloudflarestorage.com"


def _storage(jurisdiction: str | None, bucket: str) -> R2StorageHelper:
    missing = [n for n in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY") if not os.getenv(n)]
    if missing:
        _unavailable(
            f"Cloudflare R2 is not configured ({', '.join(missing)} unset): load connectors/cloudflare_r2_sim.env "
            "with the r2-sim compose override, or set a real account's values"
        )
    endpoint = _storage_endpoint(jurisdiction)
    helper = R2StorageHelper(
        access_key=os.environ["R2_ACCESS_KEY_ID"],
        secret_key=os.environ["R2_SECRET_ACCESS_KEY"],
        endpoint_url=endpoint,
    )
    try:
        helper.list_objects(bucket, prefix="it-access-check/")
    except Exception as exc:
        _unavailable(f"Cloudflare R2 bucket {bucket} not reachable at {endpoint}: {exc}")
    return helper


@pytest.fixture(scope="session")
def r2_storage() -> R2StorageHelper:
    """The account's default jurisdiction, as the test process reaches it."""
    return _storage(None, r2_bucket())


@pytest.fixture(scope="session")
def r2_eu_storage() -> R2StorageHelper:
    """The account's EU jurisdiction, a bucket namespace of its own."""
    if not r2_eu_bucket():
        pytest.skip("R2_EU_TEST_BUCKET is not set: the account has no bucket in the EU jurisdiction for this test")
    return _storage("eu", r2_eu_bucket())


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def r2_connector(
    r2_storage: R2StorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    sample_data_root,
) -> AsyncGenerator[dict[str, Any], None]:
    state = await constructor(
        r2_storage,
        pipeshub_client,
        graph_provider,
        sample_data_root,
        storage_name="Cloudflare R2 bucket",
        connector_type=CONNECTOR_TYPE,
        connector_config=r2_connector_config(),
        resource_name_override=r2_bucket(),
    )
    state["bucket_name"] = state["resource_name"]
    yield state
    await destructor(r2_storage, pipeshub_client, graph_provider, state, connector_type=CONNECTOR_TYPE)
