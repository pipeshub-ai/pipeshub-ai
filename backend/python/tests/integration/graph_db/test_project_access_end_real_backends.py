"""The grant an earlier removal left on a project's hidden file collection is gone before the person comes back, on every
graph store: the files are closed by id, in search and in the access check, and what a team or an ordinary collection
gives stays. The person is switched off while it runs, as a removed account is, and nobody opens the project first.

Neo4j and ArangoDB run here (backend-matrix); PostgreSQL runs ``check_project_access_ends`` from
``postgres/test_project_access_end_pg.py`` (pg-runtime).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import OrgContext, bind
from app.services.permissions.explain import ExplainNotFound, ExplainService
from app.services.principal_lifecycle.project_access import (
    end_project_file_access,
    give_back_project_file_access,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.test_kb_direct_grant_role_real_backends import (
    seen,
    world,  # noqa: F401 - the fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

APPS, USERS = CollectionNames.APPS.value, CollectionNames.USERS.value


def _opened(answers: dict[str, Any]) -> dict[str, bool]:
    """Every way a person reaches the collection or its record."""
    return {k: bool(answers[k]) for k in ("check", "check_vrid", "gated", "v3", "v2", "search", "detail", "kb_role")}


async def _explained(world: tuple, who: str, *, admitted: bool) -> bool:  # noqa: F811
    """An administrator who asks whether the person can read the file is told ``admitted``. True where the store does not explain."""
    graph, org_id, users, kb, doc = world[:5]
    if not graph._p.serves("permission_stamp_graph"):
        return True
    with bind(OrgContext(org_id, None, "job", "job:test", "t")):
        try:
            found = await ExplainService(graph._p).explain(org_id, users[who][0], doc, asker_key=users["member"][0], connector_id=kb)
        except ExplainNotFound:
            return not admitted
    return found.admitted is admitted


async def check_project_access_ends(world: tuple) -> None:  # noqa: F811
    graph, org_id, users, kb = world[:4]
    key, user_id = users["reader"]
    kv = MagicMock(update_config=AsyncMock(return_value=True))

    async def switch(who: str, *, active: bool) -> None:
        assert await graph.update_node(users[who][0], USERS, {"isActive": active})

    async def listed() -> set[str]:
        """The people the owner's check of a project's grants sees."""
        return {p["userId"] for p in await graph.list_kb_permissions(kb) if p.get("userId")}

    # An ordinary shared collection is not a project's: nothing goes.
    assert len(await end_project_file_access(graph, kv, org_id, user_id, keep=[], restore=True)) == 0
    assert await graph.update_node(kb, APPS, {"isHidden": True})
    before = await seen(world)
    assert before["reader"]["kb_role"] == "READER"
    assert await _explained(world, "reader", admitted=True)
    assert user_id in await listed()

    # Removed by an earlier release: the grant stays, and the owner's check no longer sees the person.
    await switch("reader", active=False)
    assert user_id not in await listed()
    assert (await seen(world))["reader"]["kb_role"] == "READER"
    # A collection that stays theirs, a person of another organization, someone who has it only through a team.
    assert len(await end_project_file_access(graph, kv, org_id, user_id, keep=[kb], restore=True)) == 0
    assert len(await end_project_file_access(graph, kv, org_id, "someone-else", keep=[], restore=True)) == 0
    assert len(await end_project_file_access(graph, kv, org_id, users["member"][1], keep=[], restore=True)) == 0

    # A grant from after the account was read stays; what a removal took comes back as it was when the account stays.
    assert await end_project_file_access(graph, kv, org_id, user_id, keep=[], restore=True, given_before=1) == []
    assert (await seen(world))["reader"]["kb_role"] == "READER"
    taken = await end_project_file_access(graph, kv, org_id, user_id, keep=[], restore=False)
    assert [(t["id"], t["role"]) for t in taken] == [(kb, "READER")]
    assert (await seen(world))["reader"]["kb_role"] is None
    assert await give_back_project_file_access(graph, org_id, user_id, taken) == 1
    assert (await seen(world))["reader"]["kb_role"] == "READER"

    later = get_epoch_timestamp_in_ms() + 60_000
    assert len(await end_project_file_access(graph, kv, org_id, user_id, keep=[], restore=True, given_before=later)) == 1
    # While the account is still removed, and once it is back.
    for active in (False, True):
        await switch("reader", active=active)
        now = await seen(world)
        assert not any(_opened(now["reader"]).values()), now["reader"]
        assert await _explained(world, "reader", admitted=False)
    assert now["reader"]["org_wide"] is True
    assert user_id not in await listed()
    assert {k: v for k, v in now.items() if k != "reader"} == {k: v for k, v in before.items() if k != "reader"}
    assert await graph.get_edge(key, USERS, kb, APPS, CollectionNames.PERMISSION.value, raise_on_error=True) is None

    # A grant next to a team's: only the person's own goes, and the team's still opens the files.
    assert len(await end_project_file_access(graph, kv, org_id, users["both"][1], keep=[], restore=True)) == 1
    assert (await seen(world))["both"]["kb_role"] == before["member"]["kb_role"]
    assert await _explained(world, "both", admitted=True)
    assert len(await end_project_file_access(graph, kv, org_id, user_id, keep=[], restore=True)) == 0


async def test_a_left_over_project_grant_is_gone_before_the_person_is_back(world: tuple) -> None:  # noqa: F811
    await check_project_access_ends(world)


async def check_a_handed_over_collection_stays_until_the_restore(world: tuple, *, created_by: str) -> None:  # noqa: F811
    """The owner of a project is removed and invited again, and the hand-over of its files never ran. The removal takes
    the person's access twice, before the account goes and after; the collections of their projects are named as kept in
    both, whoever created the collection. So they come back to what they had."""
    graph, org_id, users, kb = world[:4]
    key, user_id = users["reader"]
    kv = MagicMock(update_config=AsyncMock(return_value=True))
    assert await graph.update_node(kb, APPS, {"isHidden": True, "createdBy": users[created_by][0]})
    now = get_epoch_timestamp_in_ms()
    await graph.batch_delete_edges([{"from_id": key, "from_collection": USERS, "to_id": kb, "to_collection": APPS}], CollectionNames.PERMISSION.value)
    await graph.batch_create_edges(
        [{"from_id": key, "from_collection": USERS, "to_id": kb, "to_collection": APPS, "type": "USER", "role": "OWNER",
          "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.PERMISSION.value)
    await graph.ensure_app_membership(key, USERS, kb, is_external=False)
    before = await seen(world)
    assert before["reader"]["kb_role"] == "OWNER"

    assert await end_project_file_access(graph, kv, org_id, user_id, keep=[kb], restore=False) == []
    assert await graph.update_node(key, USERS, {"isActive": False})
    assert await end_project_file_access(graph, kv, org_id, user_id, keep=[kb], restore=False) == []

    later = get_epoch_timestamp_in_ms() + 60_000
    assert await end_project_file_access(graph, kv, org_id, user_id, keep=[kb], restore=True, given_before=later) == []
    assert await graph.update_node(key, USERS, {"isActive": True})
    assert await seen(world) == before
    for edges in (CollectionNames.PERMISSION.value, CollectionNames.USER_APP_RELATION.value):
        assert await graph.get_edge(key, USERS, kb, APPS, edges, raise_on_error=True) is not None


@pytest.mark.parametrize("created_by", ["reader", "both"], ids=["event-never-sent", "collection-created-by-an-editor"])
async def test_an_owner_restored_before_the_hand_over_has_their_files(world: tuple, created_by: str) -> None:  # noqa: F811
    await check_a_handed_over_collection_stays_until_the_restore(world, created_by=created_by)
