"""Live HubSpot → PipesHub checks for the personal connector.

The module fixture seeds three deals in a real HubSpot account (one owned by the PipesHub
test user's HubSpot user, one shared with them, one that is neither), syncs them through a
personal connector, and removes the deals and the connector afterwards. See README.md.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest
from app.models.entities import RecordType
from connectors.hubspot.hubspot_api import (
    delete_deal,
    hubspot_client,
    update_deal,
    wait_until_archived,
    wait_until_searchable,
)
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import wait_for_sync_completion
from helper.indexing_wait import wait_until_record_indexing_completed
from pipeshub_client import PipeshubClient, PipeshubClientError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.hubspot,
    pytest.mark.asyncio(loop_scope="session"),
]

DEALS_TYPE_ID = "0-3"
GONE_TIMEOUT = 300


def _external_id(deal_id: str) -> str:
    return f"{DEALS_TYPE_ID}:{deal_id}"


async def _incremental_sync(pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol, connector_id: str) -> None:
    pipeshub_client.resync_connector(connector_id, full_sync=False, connector_name="HubSpot")
    await wait_for_sync_completion(pipeshub_client, graph_provider, connector_id, timeout=600)


async def _wait_gone(graph_provider: GraphProviderProtocol, connector_id: str, external_id: str) -> None:
    deadline = time.monotonic() + GONE_TIMEOUT
    while await graph_provider.get_record_by_external_id(connector_id, external_id) is not None:
        assert time.monotonic() < deadline, f"{external_id} was still stored {GONE_TIMEOUT}s after the sync"
        await asyncio.sleep(5)


class TestHubSpotPersonalLive:
    async def test_01_connector_is_personal_and_enabled(
        self, hubspot_connector: str, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
    ) -> None:
        assert pipeshub_client.get_connector_status(hubspot_connector)["isActive"] is True
        app = await graph_provider.get_app_metadata_by_connector_id(hubspot_connector)
        assert app is not None
        assert app.type == "HubSpot" and app.scope == "personal"

    async def test_02_owned_deal_is_synced(
        self, hubspot_connector: str, hubspot_source: dict[str, Any], graph_provider: GraphProviderProtocol,
    ) -> None:
        deal_id = hubspot_source["deals"]["owned"]
        record = await graph_provider.get_record_by_external_id(hubspot_connector, _external_id(deal_id))
        assert record is not None
        assert record.record_type == RecordType.DEAL
        assert record.record_name == f"PipesHub IT {hubspot_source['run']} owned"
        assert f"/record/{DEALS_TYPE_ID}/{deal_id}" in (record.weburl or "")

    async def test_03_deal_shared_with_the_user_is_synced(
        self, hubspot_connector: str, hubspot_source: dict[str, Any], graph_provider: GraphProviderProtocol,
    ) -> None:
        record = await graph_provider.get_record_by_external_id(
            hubspot_connector, _external_id(hubspot_source["deals"]["shared"])
        )
        assert record is not None and record.record_type == RecordType.DEAL

    async def test_04_deal_that_is_not_theirs_is_not_synced(
        self, hubspot_connector: str, hubspot_source: dict[str, Any], graph_provider: GraphProviderProtocol,
    ) -> None:
        record = await graph_provider.get_record_by_external_id(
            hubspot_connector, _external_id(hubspot_source["deals"]["not_theirs"])
        )
        assert record is None

    async def test_05_owned_deal_stream_has_its_fields(
        self, hubspot_connector: str, hubspot_source: dict[str, Any],
        graph_provider: GraphProviderProtocol, pipeshub_client: PipeshubClient,
    ) -> None:
        record = await graph_provider.get_record_by_external_id(
            hubspot_connector, _external_id(hubspot_source["deals"]["owned"])
        )
        assert record is not None
        with pipeshub_client.stream_record(record.id, timeout=120) as response:
            response.raise_for_status()
            text = response.json()["block_groups"][0]["data"]
        assert f"# PipesHub IT {hubspot_source['run']} owned" in text
        assert "**Amount:** 1234" in text

    async def test_06_owned_deal_reaches_completed_indexing(
        self, hubspot_connector: str, hubspot_source: dict[str, Any],
        graph_provider: GraphProviderProtocol, ai_models_configured: object,
    ) -> None:
        await wait_until_record_indexing_completed(
            graph_provider, hubspot_connector, _external_id(hubspot_source["deals"]["owned"]),
            timeout=300, description="HubSpot deal indexing",
        )

    async def test_07_rename_keeps_the_record(
        self, hubspot_connector: str, hubspot_source: dict[str, Any],
        graph_provider: GraphProviderProtocol, pipeshub_client: PipeshubClient,
    ) -> None:
        deal_id = hubspot_source["deals"]["owned"]
        before = await graph_provider.get_record_by_external_id(hubspot_connector, _external_id(deal_id))
        assert before is not None
        new_name = f"PipesHub IT {hubspot_source['run']} owned renamed"
        async with hubspot_client(hubspot_source["key"]) as client:
            await update_deal(client, deal_id, {"dealname": new_name})
            await wait_until_searchable(client, [deal_id], lambda p: p.get("dealname") == new_name)

        await _incremental_sync(pipeshub_client, graph_provider, hubspot_connector)

        after = await graph_provider.get_record_by_external_id(hubspot_connector, _external_id(deal_id))
        assert after is not None and after.id == before.id
        assert after.record_name == new_name
        # The title is not part of the revision: a rename alone is not re-indexed.
        assert after.external_revision_id == before.external_revision_id

    async def test_08_unshared_deal_is_removed(
        self, hubspot_connector: str, hubspot_source: dict[str, Any],
        graph_provider: GraphProviderProtocol, pipeshub_client: PipeshubClient,
    ) -> None:
        deal_id = hubspot_source["deals"]["shared"]
        async with hubspot_client(hubspot_source["key"]) as client:
            await update_deal(client, deal_id, {"hs_shared_user_ids": ""})
            await wait_until_searchable(client, [deal_id], lambda p: not p.get("hs_shared_user_ids"))

        await _incremental_sync(pipeshub_client, graph_provider, hubspot_connector)

        await _wait_gone(graph_provider, hubspot_connector, _external_id(deal_id))

    async def test_09_deleted_deal_is_removed(
        self, hubspot_connector: str, hubspot_source: dict[str, Any],
        graph_provider: GraphProviderProtocol, pipeshub_client: PipeshubClient,
    ) -> None:
        deal_id = hubspot_source["deals"]["owned"]
        async with hubspot_client(hubspot_source["key"]) as client:
            await delete_deal(client, deal_id)
            await wait_until_archived(client, deal_id)

        await _incremental_sync(pipeshub_client, graph_provider, hubspot_connector)

        await _wait_gone(graph_provider, hubspot_connector, _external_id(deal_id))

    async def test_10_rejected_service_key_fails_connection(
        self, hubspot_source: dict[str, Any], pipeshub_client: PipeshubClient,
    ) -> None:
        instance = pipeshub_client.create_connector(
            connector_type="HubSpot",
            instance_name=f"hubspot-invalid-key-{uuid.uuid4().hex[:8]}",
            scope="personal",
            auth_type="API_TOKEN",
            config={"auth": {"apiToken": "pipeshub-it-invalid-service-key"}},
        )
        connector_id = instance.connector_id
        assert connector_id
        try:
            with pytest.raises(PipeshubClientError, match="did not accept the sign-in"):
                pipeshub_client.toggle_sync(connector_id, enable=True)
        finally:
            try:
                pipeshub_client.toggle_sync(connector_id, enable=False)
            except PipeshubClientError:
                pass
            pipeshub_client.delete_connector(connector_id)
