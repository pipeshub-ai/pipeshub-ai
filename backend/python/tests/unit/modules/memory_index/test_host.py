"""The memory projector's host in the harness worker: which orgs it projects, and when it builds its projector."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.modules.memory_index import host as host_module
from app.modules.memory_index.host import MemoryIndexHost
from app.modules.memory_index.items import PartitionKey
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


class FakeEmbeddings:
    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


class FakeConfig:
    def __init__(self) -> None:
        self.model = "openai"

    async def get_config(self, key: str, **kw: object) -> dict:
        return {"embedding": [{"provider": self.model, "isDefault": True, "configuration": {"model": "m1"}}]}


class FakeAuthority:
    async def orgs(self) -> list[str]:
        return [ON, OFF]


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
    host = MemoryIndexHost(retrieval=retrieval, config_service=config, authority=FakeAuthority(),  # type: ignore[arg-type]
                           logger=logging.getLogger("t"), sparse=sparse)
    return SimpleNamespace(host=host, built=built, config=config, retrievals=retrievals, sparse_made=sparse_made, ticked=ticked)


async def _async(value: object) -> object:
    return value


async def test_nothing_is_built_until_a_wake_up_of_an_org_with_the_harness(world: SimpleNamespace) -> None:
    assert world.built == []
    assert await world.host.catch_up(OFF, P) == PassResult(complete=True)
    assert world.built == [] and world.retrievals == []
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
