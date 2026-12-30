"""Groups of a custom source on each graph store: a used-up id, and what that means for one organization and another.

Environment and fixtures: ``test_custom_source_writer.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.sources.custom_source import rules
from app.connectors.sources.custom_source.model import (
    AccessChange,
    Change,
    Content,
    DeleteTarget,
    Grant,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.core.org_context import for_org
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture, on every store
)
from tests.integration.graph_db.test_custom_source_writer import (
    CLIENT,
    Source,
    access,
    answers,
    box,
    doc,
    s,  # noqa: F401 - the fixture, on every store
    to,
)
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from tests.integration.graph_db.test_custom_source_doors import (
        Doored,
    )

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

NAMED = (Grant("group", id="team"),)


def team(version: int, *names: str) -> Change:
    return Change("group", "team", version=version, content=Content(title="team"), access=access(version, "none", grants=to(*names)))


def code(outcomes: list) -> str | None:
    return answers(outcomes)[0][3]


async def as_organization(source: Source, work: Callable[[], Awaitable[object]]) -> object:
    """In a context of its own: one organization's is never bound inside another's."""

    async def bound() -> object:
        with for_org(source.org, job="custom-source-test"):
            return await work()

    return await asyncio.get_running_loop().create_task(bound(), context=contextvars.Context())


@pytest.fixture
async def other(s: Source) -> AsyncIterator[Source]:  # noqa: F811
    """A second organization on the same store, with ids spelt the same."""
    second = Source(s.provider)
    await as_organization(second, second.seed)
    try:
        yield second
    finally:
        await as_organization(second, second.clean)


async def test_one_organization_retiring_an_id_leaves_the_others_group_alone(s: Source, other: Source) -> None:  # noqa: F811
    async def filled(source: Source) -> None:
        await source.writer.apply(source.ctx, [team(1, "ann"), box("box"), doc("doc", grants=NAMED)])
        assert await source.who("doc") == {"ann"}

    async def untouched_then_its_own() -> None:
        assert await other.who("doc") == {"ann"}
        assert code(await other.writer.apply(other.ctx, [team(3, "bob")])) is None
        assert await other.who("doc") == {"bob"}

    await filled(s)
    await as_organization(other, lambda: filled(other))
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    assert code(await s.writer.apply(s.ctx, [team(3, "bob")])) == "group_id_retired"
    assert await s.who("doc") == set()
    await as_organization(other, untouched_then_its_own)


async def test_an_entry_that_names_a_used_up_id_is_saved_with_a_warning_and_no_reader(s: Source) -> None:  # noqa: F811
    await s.open_doors()  # or each named person is warned about too
    await s.writer.apply(s.ctx, [team(1, "bob"), box("box")])
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    outcome = (await s.writer.apply(s.ctx, [doc("doc", grants=(*to("ann"), *NAMED))]))[0]
    assert outcome.error is None
    assert [(w.code, w.ref) for w in outcome.warnings] == [("group_not_defined", "team")]
    assert await s.who("doc") == {"ann"}


async def test_an_access_change_that_grants_to_a_used_up_id_is_saved_with_a_warning(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [team(1, "bob"), box("box"), doc("doc", "ann")])
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    outcome = (await s.writer.change_access(s.ctx, [AccessChange("item", "doc", 2, 1, add=NAMED)]))[0]
    assert outcome.error is None
    assert [(w.code, w.ref) for w in outcome.warnings] == [("group_not_defined", "team")]
    assert await s.who("doc") == {"ann"}


async def test_an_id_deleted_before_it_was_sent_and_one_emptied(s: Source) -> None:  # noqa: F811
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 1)])
    assert code(await s.writer.apply(s.ctx, [team(2, "ann")])) == "group_id_retired"

    second = Change("group", "spare", version=1, content=Content(title="spare"), access=access(1, "none", "ann"))
    named = (Grant("group", id="spare"),)
    await s.writer.apply(s.ctx, [second, box("box"), doc("doc", grants=named)])
    await s.writer.apply(s.ctx, [Change("group", "spare", version=2, content=Content(title="spare"),
                                        access=access(2, "none", grants=()))])
    assert await s.who("doc") == set()
    assert code(await s.writer.apply(s.ctx, [Change("group", "spare", version=3, content=Content(title="spare"),
                                                    access=access(3, "none", "bob"))])) is None
    assert await s.who("doc") == {"bob"}


async def test_change_calls_on_a_group_take_members_out_and_say_when_the_id_is_used_up(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [team(1, "ann", "bob"), box("box"), doc("doc", grants=NAMED)])
    assert code(await s.writer.change_access(s.ctx, [AccessChange("group", "team", 2, 1, remove=to("ann"))])) is None
    assert await s.who("doc") == {"bob"}
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 3)])
    assert code(await s.writer.change_access(s.ctx, [AccessChange("group", "team", 4, 2, add=to("cat"))])) == "group_id_retired"
    assert await s.who("doc") == set()


async def test_the_same_id_in_another_source_of_the_organization_is_another_group(s: Source) -> None:  # noqa: F811
    await s.provider.batch_update_nodes(
        [{"_key": s.other_conn, "id": s.other_conn, "ingestMode": "push", "ingestCredentials": [CLIENT]}], C.APPS.value
    )
    # The people of the fixture may open the first source only.
    for key, _ in s.people.values():
        await s.provider.batch_create_edges(
            [{"from_id": key, "from_collection": C.USERS.value, "to_id": s.other_conn, "to_collection": C.APPS.value,
              "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
            C.USER_APP_RELATION.value,
        )
    second = dataclasses.replace(s.ctx, connector_id=s.other_conn)
    there = rules.internal_id(s.org, s.other_conn, "item", "doc")
    for ctx in (s.ctx, second):
        await s.writer.apply(ctx, [team(1, "ann"), box("box"), doc("doc", grants=NAMED)])
    assert (await s.who("doc"), await s.readers(there)) == ({"ann"}, {"ann"})
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    assert (await s.who("doc"), await s.readers(there)) == (set(), {"ann"})
    assert code(await s.writer.apply(second, [team(3, "bob")])) is None
    assert await s.readers(there) == {"bob"}


async def test_a_deleted_group_of_a_folder_opens_nothing_under_it(s: Source) -> None:  # noqa: F811
    top = Change("container", "top", version=1, content=Content(title="top"), access=access(1, "none", grants=NAMED))
    sub = Change("container", "sub", version=1, content=Content(title="sub"), parent="top", access=access(1, "parent", grants=()))
    under = doc("under", container="sub", inherit="container", grants=())
    await s.writer.apply(s.ctx, [team(1, "ann"), top, sub, under])
    both = (await s.who("sub", "container"), await s.who("under"))
    assert both == ({"ann"}, {"ann"})
    await s.writer.delete(s.ctx, [DeleteTarget("group", "team", 2)])
    assert (await s.who("top", "container"), await s.who("sub", "container"), await s.who("under")) == (set(), set(), set())


async def test_a_member_still_waiting_when_the_group_is_deleted_never_reads(d: Doored) -> None:  # noqa: F811
    del d.accounts["cat@x.io"]
    kept = Change("group", "kept", version=1, content=Content(title="kept"), access=access(1, "none", "cat"))
    control = doc("control", grants=(Grant("group", id="kept"),))
    await d.push(team(1, "cat"), kept, box("box"), doc("doc", grants=NAMED), control)
    await d.writer.delete(d.ctx, [DeleteTarget("group", "team", 2)])
    d.accounts["cat@x.io"] = AddressAnswer(d.uid("cat"), "life-1")
    await d.settle("cat")
    await d.hourly()
    # The control shows that the account did open.
    assert (await d.who("control"), await d.who("doc")) == ({"cat"}, set())
