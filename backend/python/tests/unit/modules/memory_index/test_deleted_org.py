"""A deleted org's memory entries go by the hourly round, from its deleted record alone: no org purge, no chat deleted.

The real host, projector and index over the in-memory vector store; only the switch, Node and the embedding model are stand-ins.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from app.modules.memory_index.node_authority import MemoryAuthorityUnavailable
from app.modules.memory_index.watermarks import ProjectionWatermarks
from tests.support.log_capture import failure_line
from tests.support.memory_index_contract import OTHER, PERSON
from tests.unit.modules.memory_index.test_removal_without_harness import (
    install,  # noqa: F401 - the fixture
)

if TYPE_CHECKING:
    from tests.unit.modules.memory_index.test_removal_without_harness import Install

GONE = "c" * 24
BOTH = {"item-1", "item-2"}


async def _held(it: Install, org: str) -> set[str]:
    it.world.org = org
    return set(await it.world.held(PERSON)) | set(await it.world.held(OTHER))


@pytest.fixture
async def two(install: Install) -> Install:  # noqa: F811
    """Two organisations, both indexed; two people each."""
    install.on.add(GONE)
    for org in (install.org, GONE):
        install.node.put(org, install.world.item(PERSON, 1))
        install.node.put(org, install.world.item(OTHER, 2))
    await install.host.round()
    for org in (install.org, GONE):
        assert await _held(install, org) == BOTH
    return install


@pytest.mark.parametrize("harness_on", [True, False])
async def test_a_deleted_org_s_entries_go_and_another_org_s_stay(two: Install, harness_on: bool) -> None:
    if not harness_on:
        two.on.clear()
    two.node.deleted = {GONE}  # only marked: its chats and people are still stored
    await two.host.round()
    assert await _held(two, GONE) == set()
    assert await _held(two, two.org) == BOTH
    await two.host.round()  # and the next round does not index it again
    assert await _held(two, GONE) == set()


async def test_an_org_deleted_before_that_no_list_names_any_more_is_cleared(two: Install) -> None:
    for key in [k for k in two.node.seq if k[0] == GONE]:  # its parts and marks were swept long ago
        del two.node.seq[key], two.node.items[key]
    two.node.deleted = {GONE}
    await two.host.round()
    assert await _held(two, GONE) == set()


async def test_an_org_that_is_only_absent_is_never_cleared(two: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    async def none() -> list[str]:
        return []

    monkeypatch.setattr(two.node, "orgs", none)
    await two.host.round()
    assert await _held(two, GONE) == BOTH


async def test_a_failed_listing_of_deleted_orgs_deletes_and_indexes_nothing(
    two: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def down() -> list[str]:
        raise MemoryAuthorityUnavailable("Node answered 503")

    two.node.deleted = {GONE}
    two.node.put(GONE, two.world.item(PERSON, 3))
    monkeypatch.setattr(two.node, "deleted_orgs", down)
    with caplog.at_level(logging.INFO):
        await two.host.round()
    assert await _held(two, GONE) == BOTH
    failure_line(caplog.records, "memory_index.round_failed", "internal", logging.ERROR)


async def test_an_org_restored_since_the_round_listed_it_keeps_its_entries(two: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [[GONE], []]

    async def restored_meanwhile() -> list[str]:
        return answers.pop(0)

    monkeypatch.setattr(two.node, "deleted_orgs", restored_meanwhile)
    await two.host.round()
    assert answers == []
    assert await _held(two, GONE) == BOTH


@pytest.mark.parametrize("fails", ["the delete raises", "entries are left"])
async def test_a_delete_that_does_not_finish_is_logged_and_done_by_the_next_round(
    two: Install, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str,
) -> None:
    async def refused(*args: object, **kw: object) -> None:
        if fails == "the delete raises":
            raise ConnectionError("store down")

    two.node.deleted = {GONE}
    two.node.put(two.org, two.world.item(PERSON, 3))
    with monkeypatch.context() as down, caplog.at_level(logging.INFO):
        down.setattr(two.world.service, "delete_points", refused)
        await two.host.round()
    error_class, level = ("unavailable", logging.WARNING) if fails == "the delete raises" else ("internal", logging.ERROR)
    failure_line(caplog.records, "memory_index.deleted_org_not_cleared", error_class, level)
    assert await _held(two, GONE) == BOTH
    await two.host.round()
    assert await _held(two, GONE) == set()
    assert await _held(two, two.org) >= BOTH


async def test_an_org_restored_after_its_entries_went_is_indexed_again_by_the_next_round(two: Install) -> None:
    two.node.deleted = {GONE}
    await two.host.round()
    assert await _held(two, GONE) == set()
    two.node.deleted = set()
    await two.host.round()  # nothing about its chats changed, so only an outdated watermark makes this a full pass
    assert await _held(two, GONE) == BOTH


@pytest.mark.parametrize("written", [0, 1])
async def test_a_clean_up_cut_short_does_not_keep_an_org_restored_right_after_out_of_the_index(
    two: Install, monkeypatch: pytest.MonkeyPatch, written: int,
) -> None:
    """The settings store refuses the first or the second write of the generation, and the org is restored before the next round."""
    move, moves = ProjectionWatermarks._move_generation, []

    async def refused(self: ProjectionWatermarks, *args: str, **kw: bool) -> int:
        if len(moves) >= written:
            raise ConnectionError("settings store down")
        moves.append(1)
        return await move(self, *args, **kw)

    two.node.deleted = {GONE}
    with monkeypatch.context() as down:
        down.setattr(ProjectionWatermarks, "_move_generation", refused)
        await two.host.round()
    assert await _held(two, GONE) == (BOTH if written == 0 else set())
    two.node.deleted = set()
    await two.host.round()
    assert await _held(two, GONE) == BOTH


async def test_a_delete_that_raises_late_vouches_for_nothing_an_org_restored_meanwhile_indexed(
    two: Install, monkeypatch: pytest.MonkeyPatch,
) -> None:
    delete, calls = two.world.service.delete_points, []

    async def raises_late(*args: object, **kw: object) -> None:
        calls.append(1)
        if len(calls) == 1:  # restored, and indexed by another worker, while the delete runs
            two.node.deleted = set()
            assert (await two.host.catch_up(GONE, PERSON)).complete
            await delete(*args, **kw)
            raise ConnectionError("store down")
        await delete(*args, **kw)

    two.node.deleted = {GONE}
    with monkeypatch.context() as down:
        down.setattr(two.world.service, "delete_points", raises_late)
        await two.host.round()
    await two.host.round()
    assert await _held(two, GONE) == BOTH


async def test_a_wake_up_paused_over_the_clean_up_indexes_nothing_and_a_restore_does(
    two: Install, monkeypatch: pytest.MonkeyPatch,
) -> None:
    projector = two.host._projector

    async def after_the_clean_up() -> object:
        paused.undo()
        two.node.deleted = {GONE}
        await asyncio.create_task(two.host.round(), context=contextvars.Context())  # another worker's
        return await projector()

    with monkeypatch.context() as paused, for_org(GONE, job="t"):
        paused.setattr(two.host, "_projector", after_the_clean_up)
        with pytest.raises(MemoryAuthorityUnavailable):
            await two.host.catch_up(GONE, PERSON)
    assert await _held(two, GONE) == set()
    two.node.deleted = set()
    await two.host.round()
    assert await _held(two, GONE) == BOTH


async def test_a_wake_up_that_arrives_after_the_clean_up_indexes_nothing_until_the_org_is_restored(two: Install) -> None:
    two.node.deleted = {GONE}
    await two.host.round()
    with for_org(GONE, job="t"):
        assert (await two.host.catch_up(GONE, PERSON)).projected == 0
    assert await _held(two, GONE) == set()
    two.node.deleted = set()
    with for_org(GONE, job="t"):
        assert (await two.host.catch_up(GONE, PERSON)).projected == 1
