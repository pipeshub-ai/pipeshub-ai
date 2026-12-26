"""The App orgId backfill where there has only ever been one organization, on both backends. A module of its own: the stores
are wiped per module, and the organizations another test leaves behind would decide this one."""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.services.graph_db.common.utils import NOBODYS_ORG, runs_for_org

pytestmark = pytest.mark.integration

TS = 1700000000000
ONLY, SECOND = "org-only", "org-second"


@pytest.fixture(params=["arango", "neo4j"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


async def _orgs(provider, *orgs: dict) -> None:
    await provider.batch_upsert_nodes(
        [{"name": org["_key"], "accountType": "enterprise", "isActive": True, "createdAtTimestamp": TS, **org} for org in orgs],
        collection=CollectionNames.ORGS.value,
    )


async def _person(provider, key: str, org: str, *, active: bool = True) -> None:
    await provider.batch_upsert_nodes(
        [{"_key": key, "userId": key, "orgId": org, "email": f"{key}@example.com", "isActive": active, "createdAtTimestamp": TS}],
        collection=CollectionNames.USERS.value,
    )


async def _app(provider, key: str, creator: str, **props) -> None:
    await provider.batch_upsert_nodes(
        [{"_key": key, "name": key, "type": Connectors.POSTGRESQL.value, "appGroup": "Database", "scope": "team", "isActive": True,
          "createdAtTimestamp": TS, "createdBy": creator, **props}], collection=CollectionNames.APPS.value,
    )


async def _org_of(provider, key: str) -> str | None:
    return (await provider.get_document(key, CollectionNames.APPS.value, raise_on_error=True)).get("orgId")


async def test_a_connector_nothing_links_is_the_only_orgs_when_its_creator_is_there(provider) -> None:
    # A company a connector brought in is not an organization of this installation.
    await _orgs(provider, {"_key": ONLY}, {"_key": "a-company", "isExternal": True, "parentOrgId": ONLY})
    await _person(provider, "here", ONLY)
    await _person(provider, "off", ONLY, active=False)
    for who in ("here", "off", "gone"):
        await _app(provider, f"app-{who}", who)

    # Two others linked one, and were erased with their people.
    erased = ["org-erased-1", "org-erased-2"]
    await _orgs(provider, *({"_key": org} for org in erased))
    await _app(provider, "app-left-behind", "erased-person")
    await provider.batch_create_edges(
        [{"from_id": org, "from_collection": CollectionNames.ORGS.value, "to_id": "app-left-behind",
          "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS} for org in erased],
        collection=CollectionNames.ORG_APP_RELATION.value,
    )
    await provider.delete_nodes_and_edges(erased, CollectionNames.ORGS.value)

    result = await provider.backfill_app_org_ids()
    assert result["backfilled"] == 2 and set(result["unowned"]) == {"app-gone", "app-left-behind"}
    for who in ("here", "off"):
        app = await provider.get_document(f"app-{who}", CollectionNames.APPS.value, raise_on_error=True)
        assert app["orgId"] == ONLY and await runs_for_org(provider, f"app-{who}", app, ONLY), who
    assert [await _org_of(provider, key) for key in ("app-gone", "app-left-behind")] == [None, None]

    again = await provider.backfill_app_org_ids()
    assert again["backfilled"] == 0 and set(again["unowned"]) == {"app-gone", "app-left-behind"}


async def test_anything_that_names_another_org_leaves_it_out(provider) -> None:
    """Even when the creator's only account is in the one that is left: there was another whose it may have been."""
    await _orgs(provider, {"_key": ONLY})
    await _person(provider, "here", ONLY)
    await _app(provider, "app-late", "here")

    async def left_out(why: str) -> None:
        assert "app-late" in (await provider.backfill_app_org_ids())["unowned"], why
        assert await _org_of(provider, "app-late") is None, why

    await _orgs(provider, {"_key": SECOND, "isActive": False})
    await left_out("an organization that is switched off")
    await provider.delete_nodes([SECOND], CollectionNames.ORGS.value)

    await _person(provider, "stranger", SECOND, active=False)
    await left_out("a person of one that is gone")
    await provider.delete_nodes(["stranger"], CollectionNames.USERS.value)

    await _app(provider, "app-theirs", "stranger", orgId=SECOND)
    await left_out("a connector of one that is gone")
    await provider.delete_nodes(["app-theirs"], CollectionNames.APPS.value)

    await _app(provider, "app-nobodys", "here", orgId=NOBODYS_ORG)
    await left_out("a connector an earlier run marked")
    assert await _org_of(provider, "app-nobodys") == NOBODYS_ORG
    await provider.delete_nodes(["app-nobodys"], CollectionNames.APPS.value)

    await provider.backfill_app_org_ids()
    assert await _org_of(provider, "app-late") == ONLY
