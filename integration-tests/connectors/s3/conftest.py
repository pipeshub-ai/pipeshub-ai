# pyright: ignore-file

"""S3 connector fixtures."""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from connector_lifecycle import RESOURCE_NAME, constructor, destructor
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.source_credentials import source_unavailable

from connectors.s3.s3_storage_helper import S3StorageHelper
from connectors.s3.sim_world import (  # noqa: F401 - fixtures of the s3_sim suite
    s3_sim,
    s3_sim_people,
    s3_world,
)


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
    return S3StorageHelper(access_key=access_key, secret_key=secret_key)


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
