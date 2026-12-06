# pyright: ignore-file

"""GCS connector fixtures."""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from connector_lifecycle import GCS_BUCKET_NAME, constructor, destructor
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.source_credentials import source_unavailable

from connectors.gcs.gcs_storage_helper import GCSStorageHelper


def gcs_connector_config() -> dict[str, Any]:
    return {
        "auth": {
            "serviceAccountJson": os.getenv("GCS_SERVICE_ACCOUNT_JSON"),
            "bucket": GCS_BUCKET_NAME,
        }
    }


@pytest.fixture(scope="session")
def gcs_storage():
    sa_json = os.getenv("GCS_SERVICE_ACCOUNT_JSON")
    if not sa_json:
        source_unavailable(
            "The Google Cloud Storage bucket this suite syncs from is not configured.",
            secrets=["GCS_SERVICE_ACCOUNT_JSON"],
        )
    return GCSStorageHelper(service_account_json=sa_json)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def gcs_connector(
    gcs_storage: GCSStorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    sample_data_root,
) -> AsyncGenerator[Dict[str, Any], None]:
    assert os.getenv("GCS_SERVICE_ACCOUNT_JSON")
    config = gcs_connector_config()

    state = await constructor(
        gcs_storage,
        pipeshub_client,
        graph_provider,
        sample_data_root,
        storage_name="GCS bucket",
        connector_type="GCS",
        connector_config=config,
        resource_name_override=GCS_BUCKET_NAME,
    )
    state["bucket_name"] = state["resource_name"]
    yield state
    await destructor(gcs_storage, pipeshub_client, graph_provider, state, connector_type="GCS")


# The fixtures of the simulator suite (*_sim_test.py).
from connectors.object_storage_sim.world import object_storage_people, storage_world  # noqa: E402,F401
