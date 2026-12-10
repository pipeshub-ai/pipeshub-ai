# pyright: ignore-file

"""Cloudflare R2 in the shared scenario matrix (``connectors/scenario_matrix.py``).

R2 uses the same connector code as S3 and MinIO (``S3CompatibleBaseConnector``),
so it shares their adapter: copy then delete is a move, and the copy keeps the
ETag the connector recognises it by. Permissions are app level: R2 has no
object ACLs.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from connectors.cloudflare_r2.conftest import (
    CONNECTOR_TYPE,
    r2_bucket,
    r2_connector_config,
)
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from connectors.scenario_matrix import Action, ConnectorScenarioMatrix
from connectors.storage_scenario_adapter import (
    APP_LEVEL_PERMISSIONS,
    S3CompatibleAdapter,
    storage_matrix,
)
from helper.graph_provider import GraphProviderProtocol
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]


class CloudflareR2Adapter(S3CompatibleAdapter):
    source = CONNECTOR_TYPE


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def scenario_adapter(
    r2_storage: R2StorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[CloudflareR2Adapter, None]:
    async with storage_matrix(
        CloudflareR2Adapter,
        storage=r2_storage,
        resource=r2_bucket(),
        client=pipeshub_client,
        graph=graph_provider,
        connector_type=CONNECTOR_TYPE,
        connector_config=r2_connector_config(),
    ) as adapter:
        yield adapter


@pytest.mark.integration
@pytest.mark.cloudflare_r2
class TestCloudflareR2ScenarioMatrix(ConnectorScenarioMatrix):
    SOURCE = CONNECTOR_TYPE
    TREE_MOVES = True
    UNSUPPORTED = {Action.CHANGE_PERMISSION.value: APP_LEVEL_PERMISSIONS}
