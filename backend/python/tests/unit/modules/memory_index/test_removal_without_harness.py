"""An org's memory entries go when their chats go, whatever its harness switch says; new ones still need the harness.

The real host, projector and index over the in-memory vector store; only the switch, Node and the embedding model are stand-ins.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app import edition
from app.core.org_context import OrgContext, current_org_id
from app.modules.memory_index import host as host_module
from app.modules.memory_index.host import MemoryIndexHost
from app.modules.memory_index.node_authority import MemoryAuthorityUnavailable
from app.modules.memory_index.projector import MemoryRemover
from app.modules.memory_index.watermarks import ProjectionWatermarks
from app.services.messaging.config import StreamMessage
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.log_capture import failure_line
from tests.support.memory_authority import InMemoryMemoryAuthority
from tests.support.memory_index_contract import OTHER, PERSON, StubEmbedder, World

_MODEL_ERROR = "model refused at host-7"


class _Authority(InMemoryMemoryAuthority):
    """Node: ``orgs`` names every org it ever marked a change for, also one whose last chat went."""

    async def orgs(self) -> list[str]:
        return sorted({org for org, _ in self.seq})


class _Embeddings:
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await StubEmbedder().embed(texts)


class Install:
    def __init__(self) -> None:
        self.world = World(InMemoryVectorDBService(), "in-memory")
        self.org = self.world.org
        self.node = self.world.authority = _Authority()
        self.on = {self.org}
        self.no_model: set[str] = set()   # orgs whose embedding model cannot be built
        self.models_built: list[str] = []
        self.host = MemoryIndexHost(
            retrieval=self._retrieval, config_service=self.world.config, authority=self.node,  # type: ignore[arg-type]
            logger=logging.getLogger("t"),
        )

    async def _retrieval(self) -> SimpleNamespace:
        return SimpleNamespace(get_embedding_model_instance=self._embeddings, vector_db_service=self.world.service,
                               collection_registry=self.world.registry)

    async def _embeddings(self) -> _Embeddings:
        org = current_org_id()  # an org's model settings are read as that org: MissingOrgContext when none is bound
        if org in self.no_model:
            raise RuntimeError(_MODEL_ERROR)
        self.models_built.append(org)
        return _Embeddings()

    async def harness_on(self, config: object) -> bool:
        return current_org_id() in self.on

    async def wake(self, partition=PERSON) -> bool:
        return await self.host.wake_up_handler()(StreamMessage(
            eventType="memory_index.changed", payload={"partitionKey": str(partition)},
            org_ctx=OrgContext(self.org, None, "service", "envelope", "-")))

    async def index_two_chats(self) -> None:
        for n in (1, 2):
            self.node.put(self.org, self.world.item(PERSON, n))
        assert await self.wake()
        assert set(await self.world.held(PERSON)) == {"item-1", "item-2"}
        self.models_built.clear()


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Install:
    it = Install()
    monkeypatch.setattr(host_module, "is_agent_harness_on", it.harness_on)
    return it


async def test_a_chat_deleted_with_the_harness_off_leaves_the_index(install: Install) -> None:
    await install.index_two_chats()
    install.on.clear()
    install.node.erase(install.org, PERSON, "item-1")
    assert await install.wake()
    assert set(await install.world.held(PERSON)) == {"item-2"}
    assert install.models_built == []  # removing needs no embedding model


async def test_nothing_new_is_indexed_with_the_harness_off_and_it_is_once_the_harness_is_on_again(install: Install) -> None:
    await install.index_two_chats()
    install.on.clear()
    install.node.put(install.org, install.world.item(PERSON, 3))
    install.node.put(install.org, install.world.item(OTHER, 4))
    assert await install.wake() and await install.wake(OTHER)
    await install.host.round()
    assert set(await install.world.held(PERSON)) == {"item-1", "item-2"}
    assert await install.world.held(OTHER) == {}
    install.on.add(install.org)
    assert await install.wake()  # the watermark did not move on, so the change made meanwhile is still read
    assert set(await install.world.held(PERSON)) == {"item-1", "item-2", "item-3"}


async def test_an_item_put_back_while_a_removal_deletes_it_is_written_again_by_the_next_wake_up(install: Install) -> None:
    """The harness comes on during a removal, and the projector restores the item between the removal's read and its delete."""
    await install.index_two_chats()
    index = install.world.index  # the removal's own; the host builds another
    install.node.erase(install.org, PERSON, "item-1")
    delete = index.delete_items

    async def restored_first(*args: object) -> None:
        install.node.put(install.org, install.world.item(PERSON, 1))
        assert await install.wake()
        await delete(*args)  # type: ignore[arg-type]

    index.delete_items = restored_first  # type: ignore[method-assign,assignment]
    await install.world.run(MemoryRemover(index, install.node, logging.getLogger("t")).catch_up(install.org, PERSON))
    assert set(await install.world.held(PERSON)) == {"item-2"}
    assert await install.world.watermarks.orgs() == {install.org}  # still found by a round that lists watermarks
    assert await install.wake()
    assert set(await install.world.held(PERSON)) == {"item-1", "item-2"}


async def test_a_removal_whose_watermark_cannot_be_outdated_deletes_nothing_and_is_done_by_the_retry(
    install: Install, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await install.index_two_chats()
    install.on.clear()
    install.node.erase(install.org, PERSON, "item-1")

    async def refused(*args: object) -> None:
        raise RuntimeError("store down")

    with monkeypatch.context() as down:
        down.setattr(ProjectionWatermarks, "outdate", refused)
        with pytest.raises(RuntimeError):
            await install.wake()
        assert set(await install.world.held(PERSON)) == {"item-1", "item-2"}
    assert await install.wake()
    assert set(await install.world.held(PERSON)) == {"item-2"}


async def test_the_round_removes_what_was_left_behind_in_an_org_with_the_harness_off(install: Install) -> None:
    """Every wake-up was lost, a person is gone, and the org has no chat left: the first round clears all of it."""
    install.node.put(install.org, install.world.item(OTHER, 9))
    assert await install.wake(OTHER)
    await install.index_two_chats()
    install.on.clear()
    for n in (1, 2):
        install.node.erase(install.org, PERSON, f"item-{n}")
    install.node.erase_owner(install.org, OTHER)
    await install.host.round()
    assert await install.world.held(PERSON) == {} and await install.world.held(OTHER) == {}
    assert install.models_built == []


async def test_a_chat_that_cannot_be_read_is_never_taken_for_a_deleted_one(install: Install) -> None:
    await install.index_two_chats()
    install.on.clear()

    async def down(*a: object) -> None:
        raise MemoryAuthorityUnavailable("down")

    install.node.list_partition = down  # type: ignore[method-assign,assignment]
    with pytest.raises(MemoryAuthorityUnavailable):
        await install.wake()
    await install.host.round()
    assert set(await install.world.held(PERSON)) == {"item-1", "item-2"}


async def test_the_round_reads_each_orgs_settings_as_that_org_and_one_failing_org_does_not_stop_the_others(
    install: Install, caplog: pytest.LogCaptureFixture,
) -> None:
    await install.index_two_chats()
    install.on.clear()
    install.node.erase(install.org, PERSON, "item-1")
    broken, healthy = "0" * 24, "1" * 24  # sorted before the random org of the world
    for org in (broken, healthy):
        install.on.add(org)
        install.node.put(org, install.world.item(PERSON, 1))
    install.no_model.add(broken)
    with caplog.at_level(logging.WARNING):
        await install.host.round()
    failure_line(caplog.records, "memory_index.round_failed", "internal", logging.ERROR, _MODEL_ERROR)
    assert set(install.models_built) == {healthy}
    assert set(await install.world.held(PERSON)) == {"item-2"}


async def test_a_build_with_settings_kept_per_org_lists_no_settings_outside_an_org(
    install: Install, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await install.index_two_chats()
    install.on.clear()
    install.node.erase(install.org, PERSON, "item-1")

    async def refused(directory: str) -> list[str]:
        raise AssertionError("listed with no org bound")

    monkeypatch.setattr(edition, "settings_kept_per_org", lambda: True)
    monkeypatch.setattr(install.world.config, "list_keys_in_directory", refused)
    await install.host.round()
    assert set(await install.world.held(PERSON)) == {"item-2"}
