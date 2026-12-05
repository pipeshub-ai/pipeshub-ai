"""Live HubSpot fixtures: deals seeded for one run, and one personal PipesHub connector."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from ai_models_setup import SeededAIModel
from connectors.hubspot.hubspot_api import (
    all_pages,
    create_deal,
    delete_deal,
    hubspot_client,
    service_key,
    wait_until_searchable,
)
from helper.clients.ai_models_client import AIModelsClient
from helper.graph_provider import GraphProviderProtocol
from helper.graph_provider_utils import wait_for_sync_completion
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient

logger = logging.getLogger("hubspot-live-it")


@pytest.fixture(scope="session")
def ai_models_configured(pipeshub_client: PipeshubClient) -> SeededAIModel:
    """Use the account's existing default models, as the Zendesk suite does."""
    models_client = AIModelsClient(pipeshub_client)
    selected: dict[str, dict[str, Any]] = {}
    for model_type in ("llm", "embedding"):
        response = models_client.get_models_by_type(model_type)
        response.raise_for_status()
        defaults = [m for m in response.json().get("models") or [] if m.get("isDefault")]
        if len(defaults) != 1:
            pytest.fail(f"HubSpot live tests need one default {model_type} model in the PipesHub account.")
        selected[model_type] = defaults[0]
    llm = selected["llm"]
    return SeededAIModel(
        model_type="llm",
        provider=llm["provider"],
        model_name=llm["configuration"]["model"],
        model_key=llm["modelKey"],
        owned=False,
    )


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def hubspot_source(
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncIterator[dict[str, Any]]:
    """The HubSpot user matching the PipesHub test user, and three deals seeded for this run.

    The connector is personal: it syncs the records of the HubSpot user whose email is the
    connector creator's, so that user must exist in the test account and must not be a Super
    Admin (a Super Admin gets every record, which would hide the per-user filtering).
    """
    key = service_key()
    pipeshub_user = await graph_provider.graph_find_user_by_user_id(pipeshub_client.acting_user_id or "")
    email = ((pipeshub_user or {}).get("email") or os.getenv("PIPESHUB_TEST_USER_EMAIL") or "").strip().lower()
    assert email, "Could not read the PipesHub test user's email"

    async with hubspot_client(key) as client:
        users = await all_pages(client, "/settings/v3/users/")
        user = next((u for u in users if (u.get("email") or "").strip().lower() == email), None)
        if user is None or user.get("superAdmin"):
            source_unavailable(
                "The HubSpot test account needs a user, not a Super Admin, with the email of the PipesHub "
                "account the suite runs as (see connectors/hubspot/README.md).",
                secrets=["HUBSPOT_TEST_SERVICE_KEY", "PIPESHUB_TEST_USER_EMAIL"],
            )
        owners = await all_pages(client, "/crm/v3/owners/")
        owner_id = next((str(o["id"]) for o in owners if str(o.get("userId")) == str(user["id"])), None)
        assert owner_id, "The PipesHub test user's HubSpot user has no active owner record"

        run = uuid.uuid4().hex[:8]
        seeds = {
            "owned": {"dealname": f"PipesHub IT {run} owned", "amount": "1234", "hubspot_owner_id": owner_id},
            "shared": {"dealname": f"PipesHub IT {run} shared", "hs_shared_user_ids": str(user["id"])},
            "not_theirs": {"dealname": f"PipesHub IT {run} not theirs"},
        }
        # Recorded one by one inside the try: a failed create still deletes the deals made before it.
        deals: dict[str, str] = {}
        try:
            for name, properties in seeds.items():
                deals[name] = await create_deal(client, properties)
            await wait_until_searchable(client, list(deals.values()))
            yield {"key": key, "user": user, "owner_id": owner_id, "run": run, "deals": deals}
        finally:
            for deal_id in deals.values():
                try:
                    await delete_deal(client, deal_id)
                except Exception:
                    logger.exception("Could not delete seeded HubSpot deal %s", deal_id)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def hubspot_connector(
    hubspot_source: dict[str, Any],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncIterator[str]:
    instance = pipeshub_client.create_connector(
        connector_type="HubSpot",
        instance_name=f"hubspot-live-it-{hubspot_source['run']}",
        scope="personal",
        auth_type="API_TOKEN",
        config={"auth": {"apiToken": hubspot_source["key"]}},
    )
    connector_id = instance.connector_id
    assert connector_id, "PipesHub did not return a HubSpot connector ID"
    try:
        pipeshub_client.toggle_sync(connector_id, enable=True)
        await wait_for_sync_completion(pipeshub_client, graph_provider, connector_id, min_records=2, timeout=600)
        yield connector_id
    finally:
        try:
            pipeshub_client.toggle_sync(connector_id, enable=False)
        except Exception:
            logger.exception("Could not disable HubSpot test connector %s", connector_id)
        try:
            pipeshub_client.delete_connector(connector_id)
            await graph_provider.assert_all_records_cleaned(connector_id, timeout=300)
        except Exception:
            logger.exception("HubSpot test connector %s could not be fully cleaned up", connector_id)
            raise
