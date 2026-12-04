# pyright: ignore-file

"""Azure Blob connector fixtures.

The suite runs against a real storage account (AZURE_BLOB_CONNECTION_STRING) or against
Azurite, the emulator CI starts (deployment/docker-compose/integration/docker-compose.integration.azure-blob-sim.yml,
settings in connectors/azure_blob_sim.env). With the emulator the test process and the
connector reach it at different addresses: the test process on the published port, the
connector, which runs inside the compose network, by service name. So the connector is
configured with AZURE_BLOB_CONNECTOR_CONNECTION_STRING; against Azure both use the one string.
"""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio
from azure.storage.blob import BlobServiceClient  # type: ignore[import-not-found]

from connector_lifecycle import RESOURCE_NAME, constructor, destructor
from connector_lifecycle import source_unavailable as source_unreachable
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.run_folder import RUN_FOLDER_PREFIX
from helper.source_credentials import source_unavailable

from connectors.azure_blob.azure_blob_storage_helper import AzureBlobStorageHelper

SIM_ENV = "AZURE_BLOB_SIM"
CONNECTOR_CONNECTION_STRING_ENV = "AZURE_BLOB_CONNECTOR_CONNECTION_STRING"

# Azure refuses a wrong account key or an expired SAS with 403 AuthenticationFailed. Azurite
# refuses both with 403 AuthorizationFailure, and the same first line of message; the connector
# treats either code as rejected credentials (_AUTH_ERROR_CODES in its connector.py).
AZURE_REFUSED_CODES = ("AuthenticationFailed",)
AZURITE_REFUSED_CODES = ("AuthenticationFailed", "AuthorizationFailure")


def azure_blob_sim() -> bool:
    """Whether this run is against Azurite rather than a real storage account."""
    return os.getenv(SIM_ENV, "").strip().lower() in {"1", "true", "yes"}


def refused_credential_codes() -> tuple[str, ...]:
    """The error codes a refused key or SAS may be reported with on this run's service."""
    return AZURITE_REFUSED_CODES if azure_blob_sim() else AZURE_REFUSED_CODES


def azure_blob_connection_string() -> str | None:
    """The connection string the connector is given; the test process may use another (see above)."""
    return os.getenv(CONNECTOR_CONNECTION_STRING_ENV) or os.getenv("AZURE_BLOB_CONNECTION_STRING")


def azure_blob_connector_config() -> dict[str, Any]:
    return {"auth": {"azureBlobConnectionString": azure_blob_connection_string()}}


def azure_blob_connector_service() -> BlobServiceClient:
    """A client on the connector's endpoint, for values handed to the connector (a SAS
    connection string). It is never used to send a request: from the test process that
    endpoint does not resolve when it is the emulator's service name."""
    return BlobServiceClient.from_connection_string(azure_blob_connection_string())


@pytest.fixture(scope="session")
def azure_blob_storage():
    conn_str = os.getenv("AZURE_BLOB_CONNECTION_STRING")
    if not azure_blob_sim():
        if not conn_str:
            source_unavailable(
                "The Azure Blob container this suite syncs from is not configured.",
                secrets=["AZURE_BLOB_CONNECTION_STRING"],
            )
        return AzureBlobStorageHelper(connection_string=conn_str)

    # Against the emulator nothing is a secret: a missing setting or an emulator that is
    # not up is a broken stack, which skips locally and fails in CI.
    missing = [name for name in ("AZURE_BLOB_CONNECTION_STRING", CONNECTOR_CONNECTION_STRING_ENV) if not os.getenv(name)]
    if missing:
        source_unreachable(
            f"{SIM_ENV} is set but {', '.join(missing)} is not; load connectors/azure_blob_sim.env."
        )
    # No retries: the SDK's default backoff takes about a minute to give up on a closed port.
    probe = BlobServiceClient.from_connection_string(conn_str, retry_total=0, connection_timeout=5)
    try:
        # The container azure-blob-sim-init creates; an unused prefix keeps the listing empty.
        blobs = probe.get_container_client(RESOURCE_NAME).list_blobs(name_starts_with=f"{RUN_FOLDER_PREFIX}access-check/")
        next(iter(blobs), None)
    except Exception as exc:  # any failure here means the emulator is not usable
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        source_unreachable(
            f"Azurite not reachable at {probe.primary_endpoint}, or it has no container {RESOURCE_NAME}: {reason}"
        )
    return AzureBlobStorageHelper(connection_string=conn_str)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def azure_blob_connector(
    azure_blob_storage: AzureBlobStorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    sample_data_root,
) -> AsyncGenerator[Dict[str, Any], None]:
    config = azure_blob_connector_config()

    state = await constructor(
        azure_blob_storage,
        pipeshub_client,
        graph_provider,
        sample_data_root,
        storage_name="Azure Blob container",
        connector_type="Azure Blob",
        connector_config=config,
    )
    state["container_name"] = state["resource_name"]
    yield state
    await destructor(
        azure_blob_storage,
        pipeshub_client,
        graph_provider,
        state,
        connector_type="Azure Blob",
    )
