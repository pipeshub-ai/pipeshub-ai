"""Removing a person: what they could reach is handed to an admin, or deleted when the admin asks for that.

At the removal the person's sign-ins stop working. Once the grace window has passed the janitor's user purge
(``userPurge``) erases them: by default their knowledge bases pass to an admin; with ``deleteData=true`` a knowledge
base only they could reach is deleted, and one they had shared still passes to an admin.

The stack shortens the grace window and the purge interval (``USER_PURGE_GRACE_SECONDS``,
``JANITOR_USER_PURGE_INTERVAL_SECONDS`` in the integration Compose files). The purge is a dry run by default; each
test turns it on for its own run and puts the setting back.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any

import pytest
import requests
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]

from helper.data_retention import retention_changed, wait_for
from helper.graph_provider import GraphProviderProtocol  # type: ignore[import-not-found]
from helper.kb_sharing import all_team_id
from helper.second_user import SecondUser, create_second_user, delete_second_user

logger = logging.getLogger("cleanup-user-remove")

pytestmark = [pytest.mark.integration, pytest.mark.cleanup, pytest.mark.asyncio(loop_scope="session")]

PURGE_TIMEOUT_SEC = int(os.getenv("USER_PURGE_IT_TIMEOUT", "600"))
APPS = "apps"


def _create_kb(user: SecondUser) -> str:
    resp = requests.post(
        f"{user.base_url}/api/v1/knowledgeBase/", headers=user.headers,
        json={"kbName": f"it-remove-{uuid.uuid4().hex[:8]}"}, timeout=user.timeout,
    )
    assert resp.status_code in (200, 201), f"creating a knowledge base as {user.email}: {resp.status_code} {resp.text[:300]}"
    kb_id = str(resp.json().get("id") or "")
    assert kb_id, f"the knowledge base create answered no id: {resp.text[:300]}"
    return kb_id


def _share_with_everyone(user: SecondUser, org_id: str, kb_id: str) -> None:
    resp = requests.post(
        f"{user.base_url}/api/v1/knowledgeBase/{kb_id}/permissions", headers=user.headers,
        json={"userIds": [], "teamIds": [all_team_id(org_id)], "role": "READER"}, timeout=user.timeout,
    )
    assert resp.status_code == 201, f"sharing {kb_id} with the org: {resp.status_code} {resp.text[:300]}"


def _remove(client: PipeshubClient, user: SecondUser, *, delete_data: bool) -> None:
    resp = requests.delete(
        f"{client.base_url}/api/v1/users/{user.user_id}", headers=client._headers(),
        params={"deleteData": "true"} if delete_data else None, timeout=client.timeout_seconds,
    )
    assert resp.status_code < 300, f"removing {user.email}: {resp.status_code} {resp.text[:300]}"


def _kb_live(doc: dict[str, Any] | None) -> bool:
    return bool(doc) and not doc.get("isDeleted") and doc.get("status") != "DELETING"


async def _purged(graph_provider: GraphProviderProtocol, user: SecondUser) -> None:
    """Waits until the purge erased the person from the graph, its last step before the account itself."""
    deadline = time.monotonic() + PURGE_TIMEOUT_SEC
    while await graph_provider.graph_find_user_by_user_id(user.user_id) is not None:
        assert time.monotonic() < deadline, (
            f"{user.email} is still in the graph {PURGE_TIMEOUT_SEC}s after the removal: the user purge did not run "
            "(is userPurge on, and USER_PURGE_GRACE_SECONDS short on this stack?)")
        await asyncio.sleep(10)


def _sign_in_refused(user: SecondUser) -> bool:
    return user.get("/api/v1/knowledgeBase?page=1&limit=1").status_code in (401, 403)


async def test_removed_persons_private_kb_goes_to_an_admin_by_default(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    try:
        kb_id = _create_kb(user)
        _remove(client, user, delete_data=False)
        removed = True
        wait_for(lambda: _sign_in_refused(user), f"{user.email}'s session to be refused after the removal", timeout=120)

        with retention_changed(client, tasks={"userPurge": {"enabled": True, "dryRun": False}}):
            await _purged(graph_provider, user)

        doc = await graph_provider.get_document(kb_id, APPS)
        assert _kb_live(doc), f"the removed person's knowledge base {kb_id} was not handed to an admin: {doc}"
    finally:
        if not removed:
            delete_second_user(client, user)


async def test_delete_data_deletes_only_what_nobody_else_reaches(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    try:
        private_kb = _create_kb(user)
        shared_kb = _create_kb(user)
        _share_with_everyone(user, client.org_id, shared_kb)
        _remove(client, user, delete_data=True)
        removed = True
        wait_for(lambda: _sign_in_refused(user), f"{user.email}'s session to be refused after the removal", timeout=120)
        assert _kb_live(await graph_provider.get_document(private_kb, APPS)), (
            "the private knowledge base went at the removal; it must stay until the purge, so a restore gets it back")

        with retention_changed(client, tasks={"userPurge": {"enabled": True, "dryRun": False}}):
            await _purged(graph_provider, user)

            async def private_gone() -> bool:
                return not _kb_live(await graph_provider.get_document(private_kb, APPS))

            for _ in range(30):
                if await private_gone():
                    break
                await asyncio.sleep(5)
            assert await private_gone(), f"the private knowledge base {private_kb} is still live after a deleteData purge"

        shared = await graph_provider.get_document(shared_kb, APPS)
        assert _kb_live(shared), f"the shared knowledge base {shared_kb} was deleted; it should pass to an admin: {shared}"
    finally:
        if not removed:
            delete_second_user(client, user)
