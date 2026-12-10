# pyright: ignore-file

"""
Cloudflare R2 Connector – Bucket Names filter integration test
==============================================================

  TC-ACCESS-REVOKE-001 — A bucket taken out of the Bucket Names filter leaves the index:
                         its records and record group go, the other bucket's stay.

Both buckets (R2_TEST_BUCKET and R2_SECOND_TEST_BUCKET) are pre-made: by r2-init in
the simulator, by an admin on a real account. R2 refuses ListBuckets' max-buckets
and prefix, so this also covers the data source dropping them when the filter's
options and the sync list the buckets.
"""

from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from connectors.cloudflare_r2.conftest import (
    CONNECTOR_TYPE,
    r2_bucket,
    r2_connector_config,
    r2_second_bucket,
)
from connectors.cloudflare_r2.r2_storage_helper import R2StorageHelper
from connectors.s3.s3_bucket_filter import (
    assert_deselected_bucket_leaves_the_index,
    two_bucket_connector,
)
from helper.graph_provider import GraphProviderProtocol
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def r2_two_bucket_connector(
    r2_storage: R2StorageHelper,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[dict[str, Any], None]:
    async with two_bucket_connector(
        r2_storage, pipeshub_client, graph_provider,
        connector_type=CONNECTOR_TYPE, config=r2_connector_config(), kept=r2_bucket(), second=r2_second_bucket(),
    ) as state:
        yield state


@pytest.mark.integration
@pytest.mark.cloudflare_r2
@pytest.mark.asyncio(loop_scope="session")
class TestCloudflareR2BucketFilter:
    async def test_tc_access_revoke_001_a_deselected_bucket_leaves_the_index(
        self,
        r2_two_bucket_connector: dict[str, Any],
        pipeshub_client: PipeshubClient,
        graph_provider: GraphProviderProtocol,
    ) -> None:
        await assert_deselected_bucket_leaves_the_index(r2_two_bucket_connector, pipeshub_client, graph_provider)
