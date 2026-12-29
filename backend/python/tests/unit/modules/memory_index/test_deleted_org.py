"""A deleted org's memory entries go by the hourly round, from its deleted record alone: no org purge, no chat deleted.

The real host, projector and index over the in-memory vector store; only the switch, Node and the embedding model are stand-ins.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.modules.memory_index.node_authority import MemoryAuthorityUnavailable
from tests.support.log_capture import failure_line
from tests.support.memory_index_contract import OTHER, PERSON
from tests.unit.modules.memory_index.test_removal_without_harness import (
    install,  # noqa: F401 - the fixture
)

if TYPE_CHECKING:
    from tests.unit.modules.memory_index.test_removal_without_harness import Install

CHILD = "c" * 24
BOTH = {"item-1", "item-2"}


async def _held(it: Install, org: str) -> set[str]:
    it.world.org = org
    return set(await it.world.held(PERSON)) | set(await it.world.held(OTHER))


@pytest.fixture
async def two(install: Install) -> Install:  # noqa: F811
    """A parent and its child organisation, both indexed; two people each."""
    install.on.add(CHILD)
    for org in (install.org, CHILD):
        install.node.put(org, install.world.item(PERSON, 1))
        install.node.put(org, install.world.item(OTHER, 2))
    await install.host.round()
    for org in (install.org, CHILD):
        assert await _held(install, org) == BOTH
    return install


@pytest.mark.parametrize("harness_on", [True, False])
async def test_a_deleted_org_s_entries_go_and_its_parent_s_stay(two: Install, harness_on: bool) -> None:
    if not harness_on:
        two.on.clear()
    two.node.deleted = {CHILD}  # only marked: its chats and people are still stored
    await two.host.round()
    assert await _held(two, CHILD) == set()
    assert await _held(two, two.org) == BOTH
    await two.host.round()  # and the next round does not index it again
    assert await _held(two, CHILD) == set()


async def test_an_org_deleted_before_that_no_list_names_any_more_is_cleared(two: Install) -> None:
    for key in [k for k in two.node.seq if k[0] == CHILD]:  # its parts and marks were swept long ago
        del two.node.seq[key], two.node.items[key]
    two.node.deleted = {CHILD}
    await two.host.round()
    assert await _held(two, CHILD) == set()


async def test_an_org_that_is_only_absent_is_never_cleared(two: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none() -> list[str]:
        return []

    monkeypatch.setattr(two.node, "orgs", none)
    await two.host.round()
    assert await _held(two, CHILD) == BOTH


async def test_a_failed_listing_of_deleted_orgs_deletes_and_indexes_nothing(
    two: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def down() -> list[str]:
        raise MemoryAuthorityUnavailable("Node answered 503")

    two.node.deleted = {CHILD}
    two.node.put(CHILD, two.world.item(PERSON, 3))
    monkeypatch.setattr(two.node, "deleted_orgs", down)
    with caplog.at_level(logging.INFO):
        await two.host.round()
    assert await _held(two, CHILD) == BOTH
    failure_line(caplog.records, "memory_index.round_failed", "internal", logging.ERROR)


async def test_an_org_restored_since_the_round_listed_it_keeps_its_entries(two: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [[CHILD], []]

    async def restored_meanwhile() -> list[str]:
        return answers.pop(0)

    monkeypatch.setattr(two.node, "deleted_orgs", restored_meanwhile)
    await two.host.round()
    assert answers == []
    assert await _held(two, CHILD) == BOTH


@pytest.mark.parametrize("fails", ["the delete raises", "entries are left"])
async def test_a_delete_that_does_not_finish_is_logged_and_done_by_the_next_round(
    two: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str,
) -> None:
    async def refused(*args: object, **kw: object) -> None:
        if fails == "the delete raises":
            raise ConnectionError("store down")

    two.node.deleted = {CHILD}
    two.node.put(two.org, two.world.item(PERSON, 3))
    with monkeypatch.context() as down, caplog.at_level(logging.INFO):
        down.setattr(two.world.service, "delete_points", refused)
        await two.host.round()
    error_class, level = ("unavailable", logging.WARNING) if fails == "the delete raises" else ("internal", logging.ERROR)
    failure_line(caplog.records, "memory_index.deleted_org_not_cleared", error_class, level)
    assert await _held(two, CHILD) == BOTH
    await two.host.round()
    assert await _held(two, CHILD) == set()
    assert await _held(two, two.org) >= BOTH


async def test_an_org_restored_after_its_entries_went_is_indexed_again_by_the_next_round(two: Install) -> None:
    two.node.deleted = {CHILD}
    await two.host.round()
    assert await _held(two, CHILD) == set()
    two.node.deleted = set()
    await two.host.round()  # nothing about its chats changed, so only an outdated watermark makes this a full pass
    assert await _held(two, CHILD) == BOTH


async def test_a_worker_that_died_after_the_delete_does_not_keep_a_restored_org_out_of_the_index(
    two: Install, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Killed(BaseException):
        pass

    async def killed(*args: object) -> int:
        raise Killed

    two.node.deleted = {CHILD}
    with monkeypatch.context() as dying:
        dying.setattr("app.modules.memory_index.index.MemoryIndex.finish_reset", killed)
        with pytest.raises(Killed):
            await two.host.round()
    assert await _held(two, CHILD) == set()
    await two.host.round()
    two.node.deleted = set()
    await two.host.round()
    assert await _held(two, CHILD) == BOTH
