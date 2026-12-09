"""Deleted permission groups and OAuth apps are erased after their grace window.

A deleted custom group stays readable (``isDeleted``) until the janitor's group purge (``groupPurge``) hard-deletes it
once ``GROUP_PURGE_GRACE_SECONDS`` has passed; the built-in ``admin`` and ``everyone`` groups cannot be deleted and the
purge never touches them. Deleting an OAuth app ends its tokens at once: the next request with one is refused, and so
is a new grant. The app row itself goes with the ``oauthApps`` purge once ``softDeleteGraceDays`` has passed and
nothing it issued is still unexpired.

The integration stacks shorten the grace windows and intervals (``GROUP_PURGE_GRACE_SECONDS``,
``DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS``, ``JANITOR_<TASK>_INTERVAL_SECONDS``). Both purges are dry runs by
default; each test turns its own on for its run and puts the setting back.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any

import pytest
import requests
from bson import ObjectId
from pipeshub_client import PipeshubClient  # type: ignore[import-not-found]
from pymongo import MongoClient

from helper.config import MONGO_DB_NAME, MONGO_URI
from helper.data_retention import retention_changed, wait_for
from helper.http.session_client import SessionClient
from helper.local_auth import session_service_account_id

logger = logging.getLogger("cleanup-group-oauth-purge")

pytestmark = [pytest.mark.integration, pytest.mark.cleanup, pytest.mark.asyncio(loop_scope="session")]

PURGE_TIMEOUT_SEC = int(os.getenv("GROUP_OAUTH_PURGE_IT_TIMEOUT", "600"))
GROUPS = "/api/v1/userGroups"
APPS = "/api/v1/oauth-clients"
ROLE_PROBE = "/api/v1/users/me/role"


def _mongo_row(collection: str, row_id: str) -> dict[str, Any] | None:
    mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        return mongo[MONGO_DB_NAME][collection].find_one({"_id": {"$in": [ObjectId(row_id), row_id]}})
    finally:
        mongo.close()


def _built_in_groups(client: PipeshubClient) -> dict[str, str]:
    resp = client.request("GET", f"{GROUPS}?page=1&limit=100")
    assert resp.status_code == 200, f"listing groups: {resp.status_code} {resp.text[:300]}"
    found = {str(g.get("type")): str(g.get("_id")) for g in resp.json().get("groups") or []
             if g.get("type") in ("admin", "everyone")}
    assert set(found) == {"admin", "everyone"}, f"the org's built-in groups are not both listed: {found}"
    return found


async def test_a_deleted_group_is_purged_and_the_built_in_groups_stay(pipeshub_client: PipeshubClient) -> None:
    client = pipeshub_client
    built_in = _built_in_groups(client)
    created = client.request("POST", GROUPS, json={"name": f"it-purge-{uuid.uuid4().hex[:8]}", "type": "custom"})
    assert created.status_code == 201, f"creating a group: {created.status_code} {created.text[:300]}"
    group_id = str(created.json()["_id"])
    deleted = False
    try:
        resp = client.request("DELETE", f"{GROUPS}/{group_id}")
        assert resp.status_code == 200, f"deleting the group: {resp.status_code} {resp.text[:300]}"
        deleted = True
        kept = client.request("GET", f"{GROUPS}/{group_id}")
        assert kept.status_code == 200 and kept.json().get("isDeleted") is True, (
            f"a deleted group must stay, marked deleted, until the purge: {kept.status_code} {kept.text[:200]}")

        refused = client.request("DELETE", f"{GROUPS}/{built_in['admin']}")
        assert refused.status_code == 403, f"the admin group could be deleted: {refused.status_code} {refused.text[:200]}"

        with retention_changed(client, tasks={"groupPurge": {"enabled": True, "dryRun": False}}):
            wait_for(lambda: client.request("GET", f"{GROUPS}/{group_id}").status_code == 404,
                     f"the purge to erase the deleted group {group_id} (is GROUP_PURGE_GRACE_SECONDS short?)",
                     timeout=PURGE_TIMEOUT_SEC, interval=10)

        for kind, gid in built_in.items():
            resp = client.request("GET", f"{GROUPS}/{gid}")
            assert resp.status_code == 200 and not resp.json().get("isDeleted"), (
                f"the {kind} group was touched by the group purge: {resp.status_code} {resp.text[:200]}")
    finally:
        if not deleted:
            client.request("DELETE", f"{GROUPS}/{group_id}")


def _create_app(session: SessionClient) -> dict[str, Any]:
    service_account = session_service_account_id(session.base_url, session.token, session.timeout_seconds)
    resp = session.request("POST", APPS, json={
        "name": f"it-purge-{uuid.uuid4().hex[:8]}",
        "allowedGrantTypes": ["client_credentials"],
        "allowedScopes": ["kb:read"],
        "tokenIdentityUserId": service_account,
    })
    assert resp.status_code == 201, f"creating an OAuth app: {resp.status_code} {resp.text[:300]}"
    app = resp.json()["app"]
    assert app.get("id") and app.get("clientId") and app.get("clientSecret"), f"the app create answered: {list(app)}"
    return app


def _grant(session: SessionClient, app: dict[str, Any]) -> requests.Response:
    return session.request("POST", "/api/v1/oauth2/token", auth=False, json={
        "grant_type": "client_credentials", "client_id": app["clientId"], "client_secret": app["clientSecret"],
    })


def _delete_app(session: SessionClient, app_id: str) -> None:
    resp = session.request("DELETE", f"{APPS}/{app_id}")
    assert resp.status_code == 200, f"deleting the OAuth app {app_id}: {resp.status_code} {resp.text[:300]}"


async def test_deleting_an_oauth_app_ends_its_tokens_at_once(user_session_client: SessionClient) -> None:
    session = user_session_client
    app = _create_app(session)
    deleted = False
    try:
        granted = _grant(session, app)
        assert granted.status_code == 200, f"the app's client_credentials grant: {granted.status_code} {granted.text[:300]}"
        token = granted.json()["access_token"]
        probe = {"Authorization": f"Bearer {token}"}
        before = session.request("GET", ROLE_PROBE, auth=False, headers=probe)
        assert before.status_code == 200, f"the app's fresh token is refused: {before.status_code} {before.text[:200]}"

        _delete_app(session, app["id"])
        deleted = True

        after = session.request("GET", ROLE_PROBE, auth=False, headers=probe)
        assert after.status_code in (401, 403), f"a deleted app's token still answers {after.status_code}: {after.text[:200]}"
        regrant = _grant(session, app)
        assert regrant.status_code >= 400, f"a deleted app was granted a new token: {regrant.status_code}"
    finally:
        if not deleted:
            session.request("DELETE", f"{APPS}/{app['id']}")


async def test_a_deleted_oauth_app_is_removed_after_the_grace_window(
    pipeshub_client: PipeshubClient, user_session_client: SessionClient,
) -> None:
    session = user_session_client
    # No token is issued: an unexpired one, revoked or not, holds the app back until it expires.
    app = _create_app(session)
    _delete_app(session, app["id"])
    assert _mongo_row("oauthApps", app["id"]) is not None, "the deleted app went at the delete; it must wait for the purge"

    with retention_changed(pipeshub_client, tasks={"oauthApps": {"enabled": True, "dryRun": False}}):
        wait_for(lambda: _mongo_row("oauthApps", app["id"]) is None,
                 f"the oauthApps purge to remove the deleted app {app['id']} "
                 "(is DATA_RETENTION_SOFT_DELETE_GRACE_SECONDS short on this stack?)",
                 timeout=PURGE_TIMEOUT_SEC, interval=10)
