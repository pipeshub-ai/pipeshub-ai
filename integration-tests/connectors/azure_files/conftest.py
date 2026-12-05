# pyright: ignore-file

"""Azure Files connector fixtures."""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from connector_lifecycle import constructor, destructor
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.source_credentials import source_unavailable

from connectors.azure_files.azure_files_storage_helper import AzureFilesStorageHelper


def azure_files_connector_config() -> dict[str, Any]:
    return {"auth": {"connectionString": os.getenv("AZURE_FILES_CONNECTION_STRING")}}


@pytest.fixture(scope="session")
def azure_files_storage():
    conn_str = os.getenv("AZURE_FILES_CONNECTION_STRING")
    if not conn_str:
        source_unavailable(
            "The Azure Files share this suite syncs from is not configured.",
            secrets=["AZURE_FILES_CONNECTION_STRING"],
        )
    return AzureFilesStorageHelper(connection_string=conn_str)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def azure_files_connector(
    azure_files_storage: AzureFilesStorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    sample_data_root,
) -> AsyncGenerator[Dict[str, Any], None]:
    config = azure_files_connector_config()

    state = await constructor(
        azure_files_storage,
        pipeshub_client,
        graph_provider,
        sample_data_root,
        storage_name="Azure Files share",
        connector_type="Azure Files",
        connector_config=config,
    )
    resource = state["resource_name"]
    state["share_name"] = resource
    state["container_name"] = resource
    yield state
    await destructor(
        azure_files_storage,
        pipeshub_client,
        graph_provider,
        state,
        connector_type="Azure Files",
    )


# The fixtures of the simulator suite (*_sim_test.py).
from connectors.object_storage_sim.world import object_storage_people, storage_world  # noqa: E402,F401
