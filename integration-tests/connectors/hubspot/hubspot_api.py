"""HubSpot REST calls the live suite uses to seed and change its own deals."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from helper.source_credentials import source_unavailable

HUBSPOT_API = "https://api.hubapi.com"
# HubSpot's CRM search shows a new or changed deal a few seconds after the write.
SEARCH_VISIBLE_TIMEOUT = 120


def service_key() -> str:
    key = os.getenv("HUBSPOT_TEST_SERVICE_KEY", "").strip()
    if not key:
        source_unavailable(
            "The live HubSpot account is not configured.",
            secrets=["HUBSPOT_TEST_SERVICE_KEY"],
        )
    return key


def hubspot_client(key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=HUBSPOT_API, headers={"Authorization": f"Bearer {key}"}, timeout=30
    )


async def all_pages(client: httpx.AsyncClient, path: str, **params: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        response = await client.get(path, params={"limit": 100, **params, **({"after": after} if after else {})})
        response.raise_for_status()
        body = response.json()
        items += body.get("results") or []
        after = ((body.get("paging") or {}).get("next") or {}).get("after")
        if not after:
            return items


async def create_deal(client: httpx.AsyncClient, properties: dict[str, str]) -> str:
    response = await client.post("/crm/v3/objects/deals", json={"properties": properties})
    response.raise_for_status()
    return str(response.json()["id"])


async def update_deal(client: httpx.AsyncClient, deal_id: str, properties: dict[str, str]) -> None:
    response = await client.patch(f"/crm/v3/objects/deals/{deal_id}", json={"properties": properties})
    response.raise_for_status()


async def delete_deal(client: httpx.AsyncClient, deal_id: str) -> None:
    response = await client.delete(f"/crm/v3/objects/deals/{deal_id}")
    if response.status_code != 404:
        response.raise_for_status()


async def wait_until_searchable(
    client: httpx.AsyncClient, deal_ids: list[str], check: Callable[[dict[str, Any]], bool] = lambda _: True,
) -> None:
    """Wait until CRM search returns these deals passing ``check``: the connector's sync reads search."""
    deadline = time.monotonic() + SEARCH_VISIBLE_TIMEOUT
    while True:
        response = await client.post(
            "/crm/v3/objects/deals/search",
            json={
                "filterGroups": [{"filters": [{"propertyName": "hs_object_id", "operator": "IN", "values": deal_ids}]}],
                "properties": ["dealname", "hs_shared_user_ids"],
                "limit": 100,
            },
        )
        response.raise_for_status()
        found = {
            str(d["id"]) for d in response.json().get("results") or []
            if check(d.get("properties") or {})
        }
        if found >= set(deal_ids):
            return
        if time.monotonic() > deadline:
            pytest.fail(f"HubSpot search did not show deals {sorted(set(deal_ids) - found)} within {SEARCH_VISIBLE_TIMEOUT}s")
        await asyncio.sleep(3)


async def wait_until_archived(client: httpx.AsyncClient, deal_id: str) -> None:
    """Wait until HubSpot lists the deal as archived: the connector's sync reads that listing."""
    deadline = time.monotonic() + SEARCH_VISIBLE_TIMEOUT
    while True:
        if any(str(d["id"]) == deal_id for d in await all_pages(client, "/crm/v3/objects/deals", archived="true")):
            return
        if time.monotonic() > deadline:
            pytest.fail(f"HubSpot did not list deal {deal_id} as archived within {SEARCH_VISIBLE_TIMEOUT}s")
        await asyncio.sleep(3)
