"""Removing a person, bringing them back, and erasing them for good.

At the removal every way the person could act ends, their personal access tokens included, and what they owned passes
to an admin: knowledge bases, and agents, where an agent that would run as its creator is switched off on the way so it
never runs with the admin's rights. Inviting the address again inside the grace window restores the account: what was
handed over comes back to them and they can sign in again, while tokens issued before the removal stay revoked. Once
the grace window has passed the janitor's user purge (``userPurge``) erases the account, which frees the address for a
new account; the old id then resolves to nothing.

The stack shortens the grace window and the purge interval (``USER_PURGE_GRACE_SECONDS``,
``JANITOR_USER_PURGE_INTERVAL_SECONDS`` in the integration Compose files). The purge is a dry run by default; the test
that needs it turns it on for its own run and puts the setting back. The restore goes through the invite route, which
needs SMTP settings (Mailpit on the integration stack).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import requests
from bson import ObjectId
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from pymongo import MongoClient

from helper.clients.users_client import UsersClient
from helper.config import MONGO_DB_NAME, MONGO_URI
from helper.data_retention import retention_changed, wait_for
from helper.graph_provider import GraphProviderProtocol  # type: ignore[import-not-found]
from helper.pipeshub_users import _restore_soft_deleted_pipeshub_user
from helper.second_user import (
    SecondUser,
    create_second_user,
    delete_second_user,
    log_in_existing_user,
    log_out_existing_user,
)

logger = logging.getLogger("cleanup-user-lifecycle")

pytestmark = [pytest.mark.integration, pytest.mark.cleanup, pytest.mark.asyncio(loop_scope="session")]

PURGE_TIMEOUT_SEC = int(os.getenv("USER_PURGE_IT_TIMEOUT", "600"))
# The hand-over and the give-back run in the connectors service, on the userDeleted and userAdded events.
EVENT_TIMEOUT_SEC = 180
APPS = "apps"
AGENTS = "agentInstances"
# Needs only a signed-in caller, no scope, so any token the person holds can be probed with it.
ROLE_PROBE = "/api/v1/users/me/role"


def _as(user: SecondUser, method: str, path: str, *, token: str | None = None, **kwargs: Any) -> requests.Response:  # noqa: ANN401
    headers = {"Authorization": f"Bearer {token or user.token}", "Content-Type": "application/json"}
    return requests.request(method, f"{user.base_url}{path}", headers=headers, timeout=user.timeout, **kwargs)


def _create_kb(user: SecondUser) -> str:
    resp = _as(user, "POST", "/api/v1/knowledgeBase/", json={"kbName": f"it-lifecycle-{uuid.uuid4().hex[:8]}"})
    assert resp.status_code in (200, 201), f"creating a knowledge base as {user.email}: {resp.status_code} {resp.text[:300]}"
    kb_id = str(resp.json().get("id") or "")
    assert kb_id, f"the knowledge base create answered no id: {resp.text[:300]}"
    return kb_id


def _mint_pat(user: SecondUser) -> str:
    resp = _as(user, "POST", "/api/v1/personal-access-tokens",
               json={"name": f"it-lifecycle-{uuid.uuid4().hex[:8]}", "expiryDays": 7})
    assert resp.status_code == 201, f"minting a personal access token as {user.email}: {resp.status_code} {resp.text[:300]}"
    return str(resp.json()["token"]["accessToken"])


def _create_agent(user: SecondUser, *, service: bool) -> str:
    body: dict[str, Any] = {"name": f"it-lifecycle-{uuid.uuid4().hex[:8]}"}
    if service:
        body["isServiceAccount"] = True
    resp = _as(user, "POST", "/api/v1/agents/create", json=body)
    assert resp.status_code == 200, f"creating an agent as {user.email}: {resp.status_code} {resp.text[:300]}"
    agent = resp.json().get("agent") or {}
    key = str(agent.get("_key") or agent.get("agentKey") or "")
    assert key, f"the agent create answered no key: {resp.text[:300]}"
    return key


def _remove(client: PipeshubClient, user: SecondUser) -> None:
    resp = client.request("DELETE", f"/api/v1/users/{user.user_id}")
    assert resp.status_code < 300, f"removing {user.email}: {resp.status_code} {resp.text[:300]}"


def _account_row(user_id: str) -> dict[str, Any] | None:
    mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        return mongo[MONGO_DB_NAME].users.find_one({"_id": {"$in": [ObjectId(user_id), user_id]}})
    finally:
        mongo.close()


async def _until(check: Callable[[], Awaitable[Any]], description: str, timeout: float) -> Any:  # noqa: ANN401
    deadline = time.monotonic() + timeout
    while True:
        value = await check()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out after {timeout}s waiting for {description}"
        await asyncio.sleep(5)


async def test_a_removed_persons_personal_access_token_stops_working(pipeshub_client: PipeshubClient) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    try:
        pat = _mint_pat(user)
        before = _as(user, "GET", ROLE_PROBE, token=pat)
        assert before.status_code == 200, f"the fresh personal access token is refused: {before.status_code} {before.text[:200]}"

        _remove(client, user)
        removed = True

        after = _as(user, "GET", ROLE_PROBE, token=pat)
        assert after.status_code in (401, 403), (
            f"the removed person's personal access token still answers {after.status_code}: {after.text[:200]}")
    finally:
        if not removed:
            delete_second_user(client, user)


async def test_restoring_a_removed_person_gives_back_their_knowledge_base_and_sign_in(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    restored: SecondUser | None = None
    try:
        kb_id = _create_kb(user)
        pat = _mint_pat(user)
        _remove(client, user)
        removed = True

        async def handed_over() -> bool:
            doc = await graph_provider.get_document(kb_id, APPS) or {}
            return doc.get("createdBy") not in (None, "", user.user_id)

        await _until(handed_over, f"{user.email}'s knowledge base to pass to an admin", EVENT_TIMEOUT_SEC)

        _restore_soft_deleted_pipeshub_user(UsersClient(client), user.email)
        removed = False

        async def given_back() -> bool:
            doc = await graph_provider.get_document(kb_id, APPS) or {}
            return doc.get("createdBy") == user.user_id and not doc.get("isDeleted")

        await _until(given_back, f"the knowledge base {kb_id} to come back to {user.email}", EVENT_TIMEOUT_SEC)

        # The removal cleared the password; the restored account is given one and signs in again.
        restored = log_in_existing_user(client, user.user_id, user.email)
        signed_in = _as(restored, "GET", ROLE_PROBE)
        assert signed_in.status_code == 200, (
            f"the restored person cannot sign in: {signed_in.status_code} {signed_in.text[:200]}")
        kbs = _as(restored, "GET", "/api/v1/knowledgeBase?page=1&limit=100")
        assert kbs.status_code == 200, f"the restored person cannot list knowledge bases: {kbs.status_code}"
        assert kb_id in kbs.text, f"the restored person does not reach their knowledge base {kb_id} again"

        stale = _as(user, "GET", ROLE_PROBE, token=pat)
        assert stale.status_code in (401, 403), (
            f"a personal access token minted before the removal works again after the restore: {stale.status_code}")
    finally:
        if restored is not None:
            log_out_existing_user(client, restored)
        if not removed:
            delete_second_user(client, user)


async def test_purge_frees_the_email_and_the_old_id_resolves_to_nothing(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    new_id = ""
    try:
        _remove(client, user)
        removed = True

        taken = client.request("POST", "/api/v1/users", json={"fullName": "IT Reused Address", "email": user.email})
        assert taken.status_code >= 400, "the address of a removed, not yet purged, account was given to a new one"

        with retention_changed(client, tasks={"userPurge": {"enabled": True, "dryRun": False}}):
            wait_for(lambda: _account_row(user.user_id) is None,
                     f"the purge to erase {user.email}'s account (is userPurge on, and USER_PURGE_GRACE_SECONDS short?)",
                     timeout=PURGE_TIMEOUT_SEC, interval=10)

        assert await graph_provider.graph_find_user_by_user_id(user.user_id) is None, (
            f"{user.email}'s graph user outlived the account")
        gone = client.request("GET", f"/api/v1/users/{user.user_id}")
        assert gone.status_code == 404, f"the purged account's id still resolves: {gone.status_code} {gone.text[:200]}"

        created = client.request("POST", "/api/v1/users", json={"fullName": "IT Reused Address", "email": user.email})
        assert created.status_code < 300, (
            f"the purged address cannot be used for a new account: {created.status_code} {created.text[:300]}")
        body = created.json()
        new_id = str(body.get("_id") or body.get("id") or "")
        assert new_id and new_id != user.user_id, f"the new account did not get a new id: {body}"
    finally:
        if not removed:
            delete_second_user(client, user)
        if new_id:
            resp = client.request("DELETE", f"/api/v1/users/{new_id}")
            if resp.status_code >= 300:
                logger.warning("could not remove the reused-address account %s: %s", new_id, resp.status_code)


async def test_agents_pass_to_an_admin_and_one_running_as_its_creator_is_switched_off(
    pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> None:
    client = pipeshub_client
    user = create_second_user(client)
    removed = False
    agents: list[str] = []
    try:
        service_agent = _create_agent(user, service=True)
        agents.append(service_agent)
        plain_agent = _create_agent(user, service=False)
        agents.append(plain_agent)

        _remove(client, user)
        removed = True

        async def both_moved() -> list[dict[str, Any]] | None:
            docs = [await graph_provider.get_document(key, AGENTS) or {} for key in (service_agent, plain_agent)]
            return docs if all(d.get("createdBy") not in (None, "", user.graph_id) for d in docs) else None

        service_doc, plain_doc = await _until(
            both_moved, f"{user.email}'s agents to pass to an admin", EVENT_TIMEOUT_SEC)
        assert service_doc.get("isActive") is False, (
            f"the service agent {service_agent} that searched as its creator is still on after the hand-over: "
            f"isActive={service_doc.get('isActive')!r}")
        assert plain_doc.get("isActive") is not False, (
            f"the ordinary agent {plain_agent} was switched off by the hand-over; only one running as its creator is")
    finally:
        if not removed:
            delete_second_user(client, user)
        for key in agents:
            resp = client.request("DELETE", f"/api/v1/agents/{key}")
            if resp.status_code >= 300:
                logger.warning("could not delete the agent %s: %s", key, resp.status_code)
