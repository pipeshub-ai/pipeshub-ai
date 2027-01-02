"""A paused custom source on each graph store: what takes access away is written and reaches the readers; nothing else
of a push is written anywhere.

Environment and fixtures: ``test_custom_source_writer.py``.
"""
from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.model import (
    AccessChange,
    Change,
    Content,
    DeleteTarget,
    Grant,
)
from app.connectors.sources.custom_source.push_addresses import AddressAnswer
from app.services.graph_db.push_rows import pen_id
from tests.integration.graph_db.test_custom_source_writer import (
    access,
    answers,
    box,
    doc,
    s,  # noqa: F401 - the fixture, on every store
    to,
)
from tests.support.saved_ingest_rows import saved_rows  # noqa: F401 - watches every test here

if TYPE_CHECKING:
    from tests.integration.graph_db.test_custom_source_writer import Source

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def codes(outcomes: list) -> list[str | None]:
    return [answer[3] for answer in answers(outcomes)]


def only(external_id: str, version: int, *names: str, inherit: str = "none") -> Change:
    """An item's access alone."""
    return Change("item", external_id, access=access(version, inherit, *names))


def team(version: int, *names: str) -> Change:
    return Change("group", "team", version=version, content=Content(title="team"), access=access(version, "none", *names))


async def pause(s: Source, paused: bool = True) -> None:  # noqa: F811
    await s.set_source(isActive=not paused)


async def person(s: Source, name: str) -> dict:  # noqa: F811
    """What is stored on the person's node, without ArangoDB's revision: locking a node there gives it a new one."""
    node = await s.provider.get_document(s.people[name][0], C.USERS.value)
    return {k: v for k, v in node.items() if k != "_rev"}


async def test_fifty_new_entries_write_nothing_and_keep_no_text(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [box("box", "ann")])
    bob = await person(s, "bob")
    stored = set(s.content.stored)
    s.sent()
    await pause(s)
    outcomes = await s.writer.apply(s.ctx, [doc(f"n{i}", "bob", f"new{i}") for i in range(50)])
    assert codes(outcomes) == ["source_paused"] * 50
    assert set(s.content.stored) == stored and s.sent() == []
    for i in (0, 49):
        assert await s.row("item", f"n{i}") is None and await s.record(f"n{i}") is None
        assert await s.provider.get_document(pen_id(s.org, f"new{i}@x.io"), C.PEOPLE.value) is None
    assert await person(s, "bob") == bob


async def test_removals_reach_the_readers_and_additions_do_not(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "bob"), doc("other", "ann")])
    await pause(s)
    s.dropped.clear()
    s.sent()

    refused = (await s.writer.apply(s.ctx, [only("doc", 2, "ann", "cat")]))[0]
    assert (refused.error.code, refused.error.details["currentAccessVersion"]) == ("source_paused", 1)
    assert await s.who("doc") == {"ann", "bob"}

    assert codes(await s.writer.apply(s.ctx, [only("doc", 2, "ann")])) == [None]
    assert await s.who("doc") == {"ann"} and (s.org, s.conn) in s.dropped
    assert codes(await s.writer.change_access(s.ctx, [AccessChange("item", "doc", 3, 2, remove=to("ann"))])) == [None]
    assert await s.who("doc") == set()

    await s.indexed("other", "vrid-1")
    s.sent()
    assert codes(await s.writer.delete(s.ctx, [DeleteTarget("item", "other", 2)])) == [None]
    assert await s.record("other") is None
    assert "deleteRecord" in [event for event, _ in s.sent()]


async def test_a_folder_and_a_group_lose_readers(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [
        team(1, "ann", "bob"), box("box", "cat", "bob"), doc("low", inherit="container"),
        doc("grouped", container=None, grants=(Grant("group", id="team"),)),
    ])
    assert await s.who("grouped") == {"ann", "bob"} and await s.who("low") == {"cat", "bob"}
    await pause(s)
    assert codes(await s.writer.apply(s.ctx, [team(2, "ann"), box("box", "cat", version=2)])) == [None, None]
    assert await s.who("grouped") == {"ann"} and await s.who("low") == {"cat"}


async def test_a_pause_between_two_entries_of_a_request_stops_the_adds_after_it(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    monkeypatch.setattr(writer, "_groups", lambda work: [[entry] for entry in work])
    write = s.writer._write

    async def then_paused(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        out = await write(*args, **kwargs)
        await pause(s)
        return out

    monkeypatch.setattr(s.writer, "_write", then_paused)
    added = [box("first", "ann"), box("second", "ann")]  # folders have no text: only the rule refuses them
    assert codes(await s.writer.apply(s.ctx, added)) == [None, "source_paused"]
    assert await s.who("first", "container") == {"ann"} and await s.row("container", "second") is None


async def test_the_locked_row_says_paused_although_the_read_before_it_did_not(
    s: Source, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    await s.writer.apply(s.ctx, [box("box")])
    await pause(s)
    read = writer._source_state
    monkeypatch.setattr(writer, "_source_state", lambda app: dataclasses.replace(read(app), paused=False))
    assert codes(await s.writer.apply(s.ctx, [box("new", "ann")])) == ["source_paused"]
    assert await s.row("container", "new") is None


async def test_a_kept_address_that_now_is_another_account_s_grants_that_account_nothing(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "cat")])
    assert await s.who("doc") == {"ann", "cat"}
    s.accounts["ann@x.io"] = AddressAnswer(s.people["bob"][1], "life-1")  # moved, and not yet settled
    await pause(s)
    assert codes(await s.writer.apply(s.ctx, [only("doc", 2, "ann")])) == ["source_paused"]
    assert await s.who("doc") == {"ann", "cat"}
    assert codes(await s.writer.change_access(s.ctx, [AccessChange("item", "doc", 2, 1, remove=to("cat"))])) == [None]
    assert await s.who("doc") == {"ann"}


async def test_a_removal_on_a_paused_source_opens_nobody_s_account(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann", "cat")])
    opened: list = []
    s.writer._open_people = lambda org, accounts: opened.append((org, accounts))
    await pause(s)
    assert codes(await s.writer.apply(s.ctx, [only("doc", 2, "ann")])) == [None]
    assert opened == []


@pytest.mark.parametrize("parent_arrives", [False, True])
async def test_a_removal_on_an_item_still_waiting_for_its_place_adds_no_reader(
    s: Source, parent_arrives: bool,  # noqa: F811
) -> None:
    await s.writer.apply(s.ctx, [box("box", "cat"), doc("doc", "ann", "bob", parent="up", inherit="parent")])
    if parent_arrives:
        await s.writer.apply(s.ctx, [doc("up", "dan")])
    before = await s.who("doc")
    assert "bob" in before
    await pause(s)
    await s.writer.apply(s.ctx, [only("doc", 2, "ann")])
    await s.writer.change_access(s.ctx, [AccessChange("item", "doc", 2, 1, remove=to("bob"))])
    after = await s.who("doc")
    assert after <= before and "bob" not in after


@pytest.mark.parametrize("by_change_call", [True, False])
async def test_a_removal_on_an_item_whose_parent_was_deleted_adds_no_reader(
    s: Source, by_change_call: bool,  # noqa: F811
) -> None:
    await s.writer.apply(s.ctx, [box("box"), doc("c", "ann", "bob", parent="p")])  # "p" is never sent
    assert codes(await s.writer.delete(s.ctx, [DeleteTarget("item", "p", 1)])) == [None]
    before = await s.who("c")
    print("readers after the parent's delete:", sorted(before))
    await pause(s)
    if by_change_call:
        sent = await s.writer.change_access(s.ctx, [AccessChange("item", "c", 2, 1, remove=to("bob"))])
    else:
        sent = await s.writer.apply(s.ctx, [only("c", 2, "ann")])
    after = await s.who("c")
    assert codes(sent) == [None]
    assert after <= before and "bob" not in after, (before, after)
