"""Where custom sources are not offered (ArangoDB), an organization that has one all the same, from a restore for example:
what would write for it refuses and changes nothing. Everywhere else, and for every organization without a source, the
same calls do what they always did.

Environment: as in ``test_custom_source_graph_writes.py``.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.config import custom_source_stores
from app.config.constants.arangodb import CollectionNames as C
from app.config.custom_source_stores import CustomSourcesNotSupported
from app.connectors.sources.custom_source.doors import has_source
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.core.org_context import for_org
from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.common import push_door
from tests.integration.graph_db.conftest import RELEASED_STORES
from tests.integration.graph_db.test_close_push_doors import world  # noqa: F401
from tests.integration.graph_db.test_custom_source_doors import d  # noqa: F401
from tests.integration.graph_db.test_custom_source_person_changes import (
    STEPS as STEPS_OF_A_REMOVAL,
)
from tests.integration.graph_db.test_custom_source_person_changes import (
    removed,  # noqa: F401
)
from tests.integration.graph_db.test_custom_source_writer import box, doc

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.integration.graph_db.test_close_push_doors import World
    from tests.integration.graph_db.test_custom_source_doors import Doored

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
logger = logging.getLogger(__name__)
ANN = "ann@x.io"
ONLY = pytest.mark.parametrize("d", ["arango"], indirect=True)
OFFERED = pytest.mark.parametrize("d", ["neo4j", "postgres"], indirect=True)
DOOR = push_door.PUSH_DOOR_FIELDS


@pytest.fixture
def as_released(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """From here on. What the tests start from was pushed before, as in a restored backup."""
    return lambda: monkeypatch.setattr(custom_source_stores, "STORES", RELEASED_STORES)


async def seen(d: Doored) -> dict[str, Any]:  # noqa: F811
    """All that a refused step could have changed."""
    return {
        "nodes": {n: await d.user(n) for n in d.people},
        "grants": {n: await d.grants(n) for n in d.people},
        "waiting": {e: await d.waiting(e) for e in ("doc", "late")},
        "readers": await d.who("doc"),
    }


async def seeded(d: Doored) -> None:  # noqa: F811
    await d.settle("ann", "bob")
    await d.push(box(), doc("doc", "ann", "bob"))
    assert await d.who("doc") == {"ann", "bob"}


STEPS: dict[str, Callable[[Doored], Awaitable[Any]]] = {
    "close": lambda d: d.provider.close_push_doors(d.org, [d.uid("ann")]),  # noqa: F811
    "remove": lambda d: d.doors.remove(d.org, d.people["ann"][0]),  # noqa: F811
    "give back": lambda d: d.doors.give_back(d.org, d.people["ann"][0]),  # noqa: F811
    "open": lambda d: d.settle("cat"),  # noqa: F811
}


@ONLY
@pytest.mark.parametrize("step", STEPS)
async def test_each_step_refuses_and_changes_nothing(d: Doored, as_released: Callable[[], None], step: str) -> None:  # noqa: F811
    await seeded(d)
    before = await seen(d)
    as_released()
    for _ in range(2):
        with pytest.raises(CustomSourcesNotSupported, match="not supported on ArangoDB yet"):
            await STEPS[step](d)
    assert await seen(d) == before


@OFFERED
@pytest.mark.parametrize("step", STEPS)
async def test_each_step_does_its_work_where_they_are_offered(d: Doored, as_released: Callable[[], None], step: str) -> None:  # noqa: F811
    await seeded(d)
    before = await seen(d)
    as_released()
    await STEPS[step](d)
    assert await seen(d) != before


@ONLY
async def test_the_hourly_pass_leaves_it_alone(d: Doored, as_released: Callable[[], None]) -> None:  # noqa: F811
    await seeded(d)
    d.accounts[ANN] = AddressAnswer(d.uid("ann"), "life-2", used_before=True)      # which the pass would act on
    before = await seen(d)
    as_released()
    await d.hourly()
    assert await seen(d) == before


async def _stub(d: Doored, name: str) -> None:  # noqa: F811
    """``name`` as a connector leaves a person it has only heard of."""
    await d.set_user(name, isActive=False, connectorStub=True, email="stub@x.io")


@pytest.mark.parametrize("source", [True, False], ids=["with a source", "without a source"])
async def test_joining_two_nodes(d: Doored, as_released: Callable[[], None], source: bool) -> None:  # noqa: F811
    await _stub(d, "cat")
    if not source:
        await d.set_source(ingestMode=None)
    before = await seen(d)
    as_released()
    join = d.provider.apply_verified_user_email(d.uid("bob"), d.org, "stub@x.io")
    if source and not d.provider.takes_custom_sources():
        with pytest.raises(CustomSourcesNotSupported):
            await join
        assert await seen(d) == before
        return
    assert (await join)["mergedStubKeys"] == [d.people["cat"][0]]
    assert await d.user("cat") is None
    assert (await d.user("bob"))["email"] == "stub@x.io"


@ONLY
@pytest.mark.parametrize("answer", ["fails", "is empty"])
async def test_joining_waits_until_the_question_for_a_source_is_answered(
    d: Doored, as_released: Callable[[], None], monkeypatch: pytest.MonkeyPatch, answer: str,  # noqa: F811
) -> None:
    await _stub(d, "cat")
    await d.set_source(ingestMode=None)
    before = await seen(d)
    as_released()
    client, asked = d.provider.http_client, []
    read = client.execute_aql

    async def unreadable(query: str, *args: object, **kwargs: object) -> list[Any]:
        if 'ingestMode == "push"' not in query:
            return await read(query, *args, **kwargs)
        asked.append(query)
        if answer == "fails":
            raise ArangoQueryError("Query failed", 503, "store down")
        return []

    with monkeypatch.context() as m:
        m.setattr(client, "execute_aql", unreadable)
        with pytest.raises(ArangoQueryError if answer == "fails" else CustomSourcesNotSupported):
            await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "stub@x.io")
    assert len(asked) == 1
    assert await seen(d) == before
    again = await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "stub@x.io")
    assert again["mergedStubKeys"] == [d.people["cat"][0]]
    assert await d.user("cat") is None
    assert (await d.user("bob"))["email"] == "stub@x.io"


async def test_a_verified_address_that_joins_nothing_is_written_as_ever(d: Doored, as_released: Callable[[], None]) -> None:  # noqa: F811
    as_released()
    assert (await d.provider.apply_verified_user_email(d.uid("bob"), d.org, "bob-2@x.io"))["mergedStubKeys"] == []
    assert (await d.user("bob"))["email"] == "bob-2@x.io"


# -- the account is removed (the event) --------------------------------------------------------------------------


@ONLY
async def test_a_removal_shuts_the_account_out_says_why_and_ends_once_the_source_is_gone(
    d: Doored, removed: Callable, as_released: Callable[[], None], caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    await seeded(d)
    held = await d.user("ann")
    as_released()
    for _ in range(2):      # the event is delivered again, and ends the same way
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert await removed() == (custom_source_stores.NOT_ON_THIS_STORE, [*STEPS_OF_A_REMOVAL, "cache"])
        assert "CustomSourcesNotSupported" in [getattr(line, "error_type", None) for line in caplog.records]
        ann = await d.user("ann")
        assert ann["isActive"] is False
        assert {f: ann.get(f) for f in DOOR} == {f: held.get(f) for f in DOOR}

    await d.set_source(ingestMode=None)     # deleted
    assert not await has_source(d.processor.data_store_provider, d.org)
    assert (await removed())[0] is True
    assert not [f for f in DOOR if (await d.user("ann")).get(f)]


async def test_a_removal_in_an_organization_without_a_source_ends_at_once(
    d: Doored, removed: Callable, as_released: Callable[[], None],  # noqa: F811
) -> None:
    await seeded(d)
    await d.set_source(ingestMode=None)
    as_released()
    assert (await removed())[0] is True
    ann = await d.user("ann")
    assert ann["isActive"] is False
    assert not [f for f in DOOR if ann.get(f)]


async def test_another_organizations_source_refuses_nothing(world: World, as_released: Callable[[], None]) -> None:  # noqa: F811
    """``world`` has two organizations without a source; the second one gets one."""
    source = f"src-{world.tag}"
    with for_org(world.other, job="test"):
        await world.provider.batch_upsert_nodes(
            [{"_key": source, "id": source, "orgId": world.other, "name": "CRM", "type": "Custom Source", "appGroup": "Custom Source",
              "scope": "team", "ingestMode": "push", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    as_released()
    try:
        with for_org(world.org, job="test"):
            assert await world.provider.close_push_doors(world.org, [world.back]) == 4
            assert await world.provider.close_push_doors(world.org, ["nobody"]) == 0
        with for_org(world.other, job="test"):
            if world.provider.takes_custom_sources():
                assert await world.provider.close_push_doors(world.other, [world.back]) == 4
            else:
                with pytest.raises(CustomSourcesNotSupported):
                    await world.provider.close_push_doors(world.other, [world.back])
                assert await world.doors(world.other) == world.seeded(world.other)
    finally:
        with for_org(world.other, job="test"):
            await world.provider.delete_nodes_and_edges([source], C.APPS.value)
