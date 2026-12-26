"""A connector created again with the OAuth client of an app that already has its name reuses that app.

The app outlives the connector's delete, so creating the connector again with the same settings
must update the app rather than fail on its name. A different client under the same name still
gets the 409.
"""

import copy
from typing import Any

import pytest
from fastapi import HTTPException

from app.connectors.api.router import _plan_oauth_app_write

# Importing a connector registers its OAuth fields: client ID, secret and instance URL.
from app.connectors.sources.gitlab_personal import (
    connector as _gitlab_personal,  # noqa: F401
)
from app.utils.oauth_config import OAUTH_APP_OWNER_FIELD

ORG_ID = "org-1"
ADMIN, ALICE = "user-admin", "user-alice"
TYPE = "GitLab Personal"
APPS = "/services/oauth/gitlabpersonal"


class InMemoryConfigService:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = copy.deepcopy(values)

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        return copy.deepcopy(self.values.get(path, default))


def _app(app_id: str, name: str, client_id: str, owner: str | None = None) -> dict[str, Any]:
    app = {
        "_id": app_id,
        "oauthInstanceName": name,
        "connectorType": TYPE,
        "orgId": ORG_ID,
        "config": {"clientId": client_id, "clientSecret": "old", "instanceUrl": "https://gitlab.example.com"},
    }
    if owner:
        app[OAUTH_APP_OWNER_FIELD] = owner
    return app


async def _plan(apps: list[dict], auth: dict[str, Any], *, user: str = ADMIN, admin: bool = True, instance_name: str = "Same") -> object:
    return await _plan_oauth_app_write(
        TYPE,
        {"instanceUrl": "https://gitlab.example.com", **auth},
        instance_name,
        user,
        ORG_ID,
        is_admin=admin,
        config_service=InMemoryConfigService({APPS: apps}),
        oauth_config_id=None,
        connector_scope="team",
        require_complete=True,
    )


@pytest.mark.asyncio
class TestReuseTheMatchingApp:
    async def test_same_name_and_client_reuses_the_app(self) -> None:
        plan = await _plan([_app("a1", "Same", "c")], {"oauthInstanceName": "Same", "clientId": "c", "clientSecret": "new"})

        assert (plan.app_id, plan.name, plan.owner_user_id, plan.keep_link) == ("a1", "Same", None, False)

    async def test_the_connector_name_finds_the_app_when_no_app_name_is_sent(self) -> None:
        plan = await _plan([_app("a1", "Same", "c")], {"clientId": "c", "clientSecret": "new"})

        assert plan.app_id == "a1"

    async def test_a_different_client_under_the_same_name_is_a_conflict(self) -> None:
        with pytest.raises(HTTPException) as e:
            await _plan([_app("a1", "Same", "c")], {"oauthInstanceName": "Same", "clientId": "other", "clientSecret": "new"})

        assert e.value.status_code == 409

    async def test_another_orgs_app_is_never_reused(self) -> None:
        other = {**_app("a1", "Same", "c"), "orgId": "org-2"}

        plan = await _plan([other], {"oauthInstanceName": "Same", "clientId": "c", "clientSecret": "new"})

        assert plan.app_id is None

    async def test_a_persons_app_is_not_the_orgs(self) -> None:
        plan = await _plan([_app("a1", "Same", "c", owner=ALICE)], {"oauthInstanceName": "Same", "clientId": "c", "clientSecret": "new"})

        assert plan.app_id is None

    async def test_a_member_who_repeats_the_app_links_it(self) -> None:
        plan = await _plan(
            [_app("a1", "Same", "c")],
            {"oauthInstanceName": "Same", "clientId": "c", "clientSecret": "old"},
            user=ALICE, admin=False,
        )

        assert (plan.app_id, plan.keep_link) == ("a1", True)

    async def test_a_member_cannot_change_the_orgs_app_by_its_name(self) -> None:
        with pytest.raises(HTTPException) as e:
            await _plan(
                [_app("a1", "Same", "c")],
                {"oauthInstanceName": "Same", "clientId": "c", "clientSecret": "new"},
                user=ALICE, admin=False,
            )

        assert e.value.status_code == 409
