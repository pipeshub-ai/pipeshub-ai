# pyright: ignore-file

"""Azure Files connector fixtures.

Two sources, one suite:

- a real storage account: ``AZURE_FILES_CONNECTION_STRING``, used by the test process and given to the connector;
- the connectors-simulator azurefiles source (deployment/docker-compose/integration/docker-compose.integration.azure-files-sim.yml),
  when ``AZURE_FILES_SIM_URL`` is set (integration-tests/connectors/azure_files_sim.env). The account is the same on
  both sides, but the endpoints differ: the test process reaches the simulator on its published port over plain
  http, the connector reaches the TLS front by its Docker name (``AZURE_FILES_SIM_CONNECTOR_URL``), since it refuses
  a file endpoint that is not https. So a connection string a test builds for the connector takes its endpoint from
  ``connector_endpoint_for``, never from the test process's client.
"""

import logging
import os
from typing import Any, AsyncGenerator, Dict
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from azure.core.exceptions import ResourceExistsError  # type: ignore[import-not-found]
from azure.storage.fileshare import ShareServiceClient  # type: ignore[import-not-found]

from connector_lifecycle import RESOURCE_NAME, constructor, destructor
from connector_lifecycle import source_unavailable as sim_unavailable
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.source_credentials import source_unavailable

from connectors.azure_files.azure_files_storage_helper import AzureFilesStorageHelper

logger = logging.getLogger("azure-files-conftest")

SIM_URL_ENV = "AZURE_FILES_SIM_URL"
SIM_CONNECTOR_URL_ENV = "AZURE_FILES_SIM_CONNECTOR_URL"
# connectors-simulator's defaults (Azurite's published development account), so a local run needs only the URLs.
SIM_DEFAULT_ACCOUNT = "devstoreaccount1"
SIM_DEFAULT_KEY = "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="


def sim_mode() -> bool:
    """Whether this run uses the simulator instead of a real storage account."""
    return bool(os.getenv(SIM_URL_ENV))


def connector_scope() -> str:
    """The scope this suite's connectors are created with. A personal connector may reach public addresses only
    (app/connectors/core/address_policy.py) and the simulator has a private one, so there they are team connectors."""
    return "team" if sim_mode() else "personal"


def _sim_connection_string(endpoint: str) -> str:
    account = os.getenv("AZURE_FILES_SIM_ACCOUNT_NAME") or SIM_DEFAULT_ACCOUNT
    key = os.getenv("AZURE_FILES_SIM_ACCOUNT_KEY") or SIM_DEFAULT_KEY
    endpoint = endpoint.rstrip("/")
    return (
        f"DefaultEndpointsProtocol={urlparse(endpoint).scheme};AccountName={account};AccountKey={key};"
        f"FileEndpoint={endpoint}"
    )


def _sim_connector_url() -> str:
    url = os.getenv(SIM_CONNECTOR_URL_ENV)
    if not url:
        # The test process's URL would be the runner's loopback, which the connector must refuse.
        raise RuntimeError(f"{SIM_URL_ENV} is set but {SIM_CONNECTOR_URL_ENV} is not; see connectors/azure_files_sim.env")
    return url.rstrip("/")


def storage_connection_string() -> str | None:
    """The test process's connection string (storage helper, SAS minting)."""
    if sim_mode():
        return _sim_connection_string(os.environ[SIM_URL_ENV])
    return os.getenv("AZURE_FILES_CONNECTION_STRING")


def connector_connection_string() -> str | None:
    """The connection string the connector is configured with."""
    if sim_mode():
        return _sim_connection_string(_sim_connector_url())
    return os.getenv("AZURE_FILES_CONNECTION_STRING")


def connector_endpoint_for(service: Any) -> str:
    """The file endpoint the connector reaches the account of ``service`` (a test-process
    ``ShareServiceClient``) at: the same endpoint on a real account, the TLS front on the simulator."""
    if sim_mode():
        return _sim_connector_url()
    return service.primary_endpoint


def azure_files_connector_config() -> dict[str, Any]:
    return {"auth": {"connectionString": connector_connection_string()}}


def _sim_storage() -> AzureFilesStorageHelper:
    """The simulator's storage helper, once the simulator answers; fails in CI when it does not."""
    url = os.environ[SIM_URL_ENV]
    try:
        _sim_connector_url()
    except RuntimeError as exc:
        sim_unavailable(str(exc))
    connection_string = storage_connection_string()
    try:
        # A signed call: proves the simulator is up and takes this account's key. One try with a short timeout: the
        # SDK's own retry policy would back off for minutes before reporting a simulator that is not running.
        probe = ShareServiceClient.from_connection_string(connection_string, retry_total=0, connection_timeout=10)
        next(iter(probe.list_shares()), None)
    except Exception as exc:  # noqa: BLE001 — any failure here means "not available"
        sim_unavailable(f"Azure Files simulator not reachable at {url}: {str(exc).splitlines()[0]}")
    helper = AzureFilesStorageHelper(connection_string=connection_string)
    try:
        # The compose file creates it at boot (CONNSIM_AZUREFILES_SHARES); a simulator started by hand may not.
        helper.create_share(RESOURCE_NAME)
        logger.info("Created share %s on the Azure Files simulator", RESOURCE_NAME)
    except ResourceExistsError:
        pass
    return helper


@pytest.fixture(scope="session")
def azure_files_storage():
    if sim_mode():
        return _sim_storage()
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
        scope=connector_scope(),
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
