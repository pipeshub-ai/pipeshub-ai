"""The memory projector's host in the harness worker: which orgs it projects, and when it builds its projector."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app import edition
from app.modules.memory_index import host as host_module
from app.modules.memory_index.authority import ChangeFeed
from app.modules.memory_index.host import MemoryIndexHost
from app.modules.memory_index.items import PartitionKey
from app.modules.memory_index.node_authority import MemoryAuthorityUnavailable
from app.modules.memory_index.projector import PassResult
from tests.support.settle import settle

ON, OFF = "a" * 24, "b" * 24
P = PartitionKey("person", "u1")


class FakeProjector:
    def __init__(self, index, authority, embedder, watermarks, logger, **kw) -> None:
        self.embedder, self.sparse = embedder, kw.get("sparse")
        self.caught: list[tuple[str, PartitionKey]] = []
        self.ticks: list[list[str]] = []
        self.ticked = kw.get("ticked") or asyncio.Event()

    async def catch_up(self, org_id: str, partition: PartitionKey) -> PassResult:
        self.caught.append((org_id, partition))
        return PassResult(complete=True, projected=1)

    async def tick(self, orgs: list[str]) -> None:
        self.ticks.append(list(orgs))
        self.ticked.set()


class FakeIndex:
    keeps_sparse = True

    def __init__(self, *a: object) -> None:
        pass

    async def indexed(self, org_id: str, partition: PartitionKey) -> list:
        return []

    async def partitions_held(self, org_id: str) -> set[PartitionKey]:
        return set()


class FakeEmbeddings:
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


class FakeConfig:
    def __init__(self) -> None:
        self.model = "openai"
        self.watermark_keys: list[str] = []

    async def get_config(self, key: str, **kw: object) -> dict:
        return {"embedding": [{"provider": self.model, "isDefault": True, "configuration": {"model": "m1"}}]}

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.watermark_keys if k.startswith(directory)]


class FakeAuthority:
    def __init__(self) -> None:
        self.seq: dict[PartitionKey, int] = {P: 1}   # Node marked P; any other partition was never marked
        self.calls: list[str] = []
        self.down = False

    async def orgs(self) -> list[str]:
        return [ON, OFF]

    async def deleted_orgs(self) -> list[str]:
        return []

    async def changes_since(self, org_id: str, partition: PartitionKey, after_seq: int) -> ChangeFeed | None:
        self.calls.append("changes_since")
        if self.down:
            raise MemoryAuthorityUnavailable("down")
        return ChangeFeed(self.seq.get(partition, 0), ())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    built: list[FakeProjector] = []
    ticked = asyncio.Event()

    def projector(*a: object, **kw: object) -> FakeProjector:
        built.append(FakeProjector(*a, **kw, ticked=ticked))
        return built[-1]

    async def harness_on(config: object) -> bool:
        from app.core.org_context import current_org_id

        return current_org_id() == ON

    monkeypatch.setattr(host_module, "MemoryProjector", projector)
    monkeypatch.setattr(host_module, "MemoryIndex", FakeIndex)
    monkeypatch.setattr(host_module, "is_agent_harness_on", harness_on)
    retrievals = []

    async def retrieval() -> SimpleNamespace:
        retrievals.append(1)
        return SimpleNamespace(get_embedding_model_instance=lambda: _async(FakeEmbeddings()),
                               vector_db_service=object(), collection_registry=object())

    sparse_made = []

    async def sparse() -> str:
        sparse_made.append(1)
        return "bm25"

    config = FakeConfig()
    authority = FakeAuthority()
    host = MemoryIndexHost(retrieval=retrieval, config_service=config, authority=authority,  # type: ignore[arg-type]
                           logger=logging.getLogger("t"), sparse=sparse)
    return SimpleNamespace(host=host, built=built, config=config, retrievals=retrievals, sparse_made=sparse_made, ticked=ticked,
                           authority=authority)


async def _async(value: object) -> object:
    return value


async def test_nothing_is_built_until_a_wake_up_of_an_org_with_the_harness(world: SimpleNamespace) -> None:
    assert world.built == []
    assert await world.host.catch_up(OFF, P) == PassResult(complete=True)
    assert world.built == [] and world.sparse_made == []  # no projector, so no embedding model either
    assert (await world.host.catch_up(ON, P)).projected == 1
    [projector] = world.built
    assert projector.caught == [(ON, P)]
    assert (projector.embedder.model, projector.embedder.dimension) == ("openai:m1", 3)
    assert projector.sparse == "bm25"


async def test_the_round_projects_only_orgs_with_the_harness_and_reuses_the_projector_until_the_model_changes(
    world: SimpleNamespace,
) -> None:
    await world.host.round()
    await world.host.round()
    assert len(world.built) == 1
    assert world.built[0].ticks == [[ON], [ON]]
    world.config.model = "azureOpenAI"
    await world.host.catch_up(ON, P)
    assert len(world.built) == 2
    assert world.built[1].embedder.model == "azureOpenAI:m1"


async def test_a_failed_round_is_logged_once_and_the_loop_goes_on(world: SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    async def broken() -> list[str]:
        raise RuntimeError("mongodb://user:secret@host")

    world.host._authority.orgs = broken
    with caplog.at_level(logging.WARNING):
        await world.host.round()
    lines = [r for r in caplog.records if "memory_index.round_failed" in r.getMessage()]
    assert len(lines) == 1
    assert "secret" not in caplog.text


async def test_run_stops_when_asked_and_runs_a_round_on_time(world: SimpleNamespace) -> None:
    stopped = asyncio.Event()
    task = asyncio.create_task(world.host.run(stopped, first_wait_s=0.01))
    await settle(world.ticked.wait())
    stopped.set()
    await settle(task)
    assert world.built and world.built[0].ticks == [[ON]]


async def test_stop_cancels_the_rounds_and_closes_the_authority_when_the_consumer_stop_raises(caplog: pytest.LogCaptureFixture) -> None:
    from app.modules.memory_index.host import MemoryIndexServices

    class BrokenConsumer:
        async def stop(self) -> None:
            raise RuntimeError("broker gone")

    class Authority:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    authority = Authority()
    services = MemoryIndexServices(host=None, authority=authority)  # type: ignore[arg-type]
    round_running = asyncio.create_task(asyncio.Event().wait())
    with caplog.at_level(logging.WARNING):
        await services.stop(BrokenConsumer(), (round_running,), logging.getLogger("t"))
    assert round_running.cancelled() and authority.closed
    assert any("memory_index.consumer_stop_failed" in r.getMessage() for r in caplog.records)


async def test_a_new_client_for_the_same_model_replaces_the_old_one_without_a_rebuild(world: SimpleNamespace) -> None:
    await world.host.catch_up(ON, P)
    [projector] = world.built
    first = projector.embedder.client
    await world.host.catch_up(ON, P)  # the retrieval service built a new client (a new key): it is the one used now
    assert len(world.built) == 1 and projector.embedder.client is not first


async def test_a_model_changed_while_its_client_was_built_is_read_again(world: SimpleNamespace) -> None:
    retrieval = await world.host._retrieval()
    real = retrieval.get_embedding_model_instance
    calls = []

    def switching() -> object:
        calls.append(1)
        if len(calls) == 1:
            world.config.model = "azureOpenAI"  # the admin changed the default between the label read and the client build
        return real()

    retrieval.get_embedding_model_instance = switching

    async def same() -> SimpleNamespace:
        return retrieval

    world.host._retrieval = same
    await world.host.catch_up(ON, P)
    assert len(calls) == 2 and world.built[0].embedder.model == "azureOpenAI:m1"


async def test_the_round_reaches_an_org_the_registry_no_longer_lists_while_the_index_holds_its_watermarks(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edition, "settings_kept_per_org", lambda: False)  # a build whose settings can be listed across orgs
    # Its last conversation was erased and the mark of that change was lost: only its own reconcile can remove its points.
    from app.modules.memory_index.watermarks import WATERMARK_DIRECTORY

    async def none() -> list[str]:
        return []

    world.host._authority.orgs = none
    world.config.watermark_keys = [f"{WATERMARK_DIRECTORY}{ON}/memory/p/person/u1", f"{WATERMARK_DIRECTORY}{OFF}/memory/generation"]
    await world.host.round()
    assert [p.ticks for p in world.built] == [[[ON]]]


UNMARKED = PartitionKey("person", "made-up")


async def test_a_hint_for_a_partition_node_never_marked_builds_nothing_and_spends_nothing(world: SimpleNamespace) -> None:
    """No retrieval service, embedder, dimension probe or projector for a partition with seq 0: one Node read, then done."""
    assert await world.host.catch_up(ON, UNMARKED) == PassResult(complete=True)
    assert world.retrievals == [] and world.built == [] and world.sparse_made == []
    assert world.authority.calls == ["changes_since"]


async def test_a_hint_for_an_unmarked_partition_is_acknowledged_even_when_the_projector_cannot_be_built(
    world: SimpleNamespace,
) -> None:
    async def broken() -> object:
        raise RuntimeError("no embedding model")

    world.host._retrieval = broken
    assert await world.host.catch_up(ON, UNMARKED) == PassResult(complete=True)


async def test_a_hint_whose_authority_is_down_is_retried_and_builds_nothing(world: SimpleNamespace) -> None:
    world.authority.down = True
    with pytest.raises(MemoryAuthorityUnavailable):
        await world.host.catch_up(ON, UNMARKED)
    assert world.retrievals == [] and world.built == []
