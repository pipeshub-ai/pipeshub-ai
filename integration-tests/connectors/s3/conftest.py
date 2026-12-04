# pyright: ignore-file

"""S3 connector fixtures.

The suite runs against real AWS with the S3_* secrets, or against the S3 simulator
(moto, deployment/docker-compose/integration/docker-compose.integration.s3-sim.yml) when
S3_TEST_ENDPOINT_URL is set: integration-tests/connectors/s3_sim.env sets it with
the simulator's fixed keys and names. The connector needs nothing in its config for
that; the compose file points every S3 connector of the stack at the simulator
(S3_CONNECTOR_ENDPOINT_URL on pipeshub-ai). A test the simulator cannot serve skips
in simulator mode only (``skip_in_simulator``), naming what moto lacks.
"""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from connector_lifecycle import RESOURCE_NAME, constructor, destructor
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.run_folder import RUN_FOLDER_PREFIX
from helper.source_credentials import source_unavailable

from connectors.s3.s3_storage_helper import S3StorageHelper


def s3_test_endpoint() -> str | None:
    """Where the test process reaches the S3 simulator, or None for real AWS."""
    return os.getenv("S3_TEST_ENDPOINT_URL") or None


def skip_in_simulator(reason: str) -> None:
    """Skip a check the simulator cannot serve; against real AWS it runs as written."""
    if s3_test_endpoint():
        pytest.skip(f"S3 simulator: {reason}")


def s3_connector_config() -> dict[str, Any]:
    """Connector config for the shared test bucket, from the suite's env vars."""
    config: dict[str, Any] = {
        "auth": {
            "accessKey": os.getenv("S3_ACCESS_KEY"),
            "secretKey": os.getenv("S3_SECRET_KEY"),
            "bucket": RESOURCE_NAME,
        }
    }
    region = os.getenv("S3_REGION")
    if region:
        config["auth"]["region"] = region
    return config


@pytest.fixture(scope="session")
def s3_storage():
    access_key = os.getenv("S3_ACCESS_KEY")
    secret_key = os.getenv("S3_SECRET_KEY")
    if not access_key or not secret_key:
        source_unavailable(
            "The S3 bucket this suite syncs from is not configured.",
            secrets=["S3_ACCESS_KEY", "S3_SECRET_KEY"],
        )
    endpoint = s3_test_endpoint()
    helper = S3StorageHelper(access_key=access_key, secret_key=secret_key, endpoint_url=endpoint)
    if endpoint:
        # CI starts the simulator itself, so not reaching it is a result, not a reason to skip.
        try:
            helper.list_objects(RESOURCE_NAME, prefix=f"{RUN_FOLDER_PREFIX}access-check/")
        except Exception as exc:  # noqa: BLE001 - any failure here means the simulator is not there
            reason = f"S3 simulator not reachable at {endpoint}: {exc}"
            if os.getenv("CI"):
                pytest.fail(reason)
            pytest.skip(reason)
    return helper


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def s3_connector(
    s3_storage: S3StorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    sample_data_root,
) -> AsyncGenerator[Dict[str, Any], None]:
    config = s3_connector_config()
    state = await constructor(
        s3_storage,
        pipeshub_client,
        graph_provider,
        sample_data_root,
        storage_name="S3 bucket",
        connector_type="S3",
        connector_config=config,
    )
    state["bucket_name"] = state["resource_name"]
    yield state
    await destructor(s3_storage, pipeshub_client, graph_provider, state, connector_type="S3")
