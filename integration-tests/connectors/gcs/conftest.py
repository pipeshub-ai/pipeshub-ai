# pyright: ignore-file

"""GCS connector fixtures.

Two sources. With GCS_SIM_URL set (connectors/gcs_sim.env), the suite syncs from the Cloud Storage emulator of
deployment/docker-compose/integration/docker-compose.integration.gcs-sim.yml and needs no credential: the connector signs in with
a key made for the run (connectors/gcs/gcs_sim.py). Otherwise it syncs from the real bucket with
GCS_SERVICE_ACCOUNT_JSON, as it always has.
"""

import os
from typing import Any, AsyncGenerator, Dict

import pytest
import pytest_asyncio

from connector_lifecycle import GCS_BUCKET_NAME, constructor, destructor
from connector_lifecycle import source_unavailable as stack_source_unavailable
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from helper.graph_provider import GraphProviderProtocol
from helper.run_folder import RUN_FOLDER_PREFIX
from helper.source_credentials import source_unavailable

from connectors.gcs import gcs_sim
from connectors.gcs.gcs_storage_helper import GCSStorageHelper


def gcs_connector_config() -> dict[str, Any]:
    service_account_json = (
        gcs_sim.service_account_json() if gcs_sim.sim_mode() else os.getenv("GCS_SERVICE_ACCOUNT_JSON")
    )
    return {
        "auth": {
            "serviceAccountJson": service_account_json,
            "bucket": GCS_BUCKET_NAME,
        }
    }


def _emulator_storage() -> GCSStorageHelper:
    url = gcs_sim.sim_url()
    helper = GCSStorageHelper(emulator_url=url)
    # The run brings the emulator up itself, so one it cannot reach fails in CI rather than skipping
    # (connector_lifecycle.source_unavailable). Listing an unused prefix also proves the bucket was made at start-up.
    try:
        helper.check_bucket(GCS_BUCKET_NAME, prefix=f"{RUN_FOLDER_PREFIX}access-check/")
    except Exception as exc:  # any failure here means "not available"
        stack_source_unavailable(
            f"The Cloud Storage emulator is not reachable at {url} (GCS_SIM_URL), or has no bucket "
            f"{GCS_BUCKET_NAME}: {exc}"
        )
    return helper


@pytest.fixture(scope="session")
def gcs_storage():
    if gcs_sim.sim_mode():
        return _emulator_storage()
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
    config = gcs_connector_config()
    assert config["auth"]["serviceAccountJson"]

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
