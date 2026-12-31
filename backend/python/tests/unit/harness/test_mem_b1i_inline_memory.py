"""Memory v2 B1i: an ordinary chat run, which Node admits inline, gets its pre-run memory packet and ``recall_memories``
its passages, as a worker's run does.

End to end through the query service's ``InlineClaimer``: its assembler and driver, the real memory index host over the
in-memory vector store (projected by the real projector, searched with the lexical and dense legs), Node's serve gate
played at the ``/memories/packet`` route, and a scripted model whose input is read back. Before B1i the inline claimer
built its assembler without the memory search, so none of this reached the model.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

import app.harness.inline as inline_module
from app.config.constants.service import config_node_constants
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.modules.memory_index.items import PartitionKey
from app.services.vector_db import sparse_embeddings
from harness_core.driver import RunDriver
from harness_core.kernel.core.messages import ToolMessage
from harness_core.logs import HarnessLog
from harness_core.memories.packet import NONE_NOTE, MemoryPacketStep
from harness_core.memories.recall_tool import (
    CHECK_UNAVAILABLE_NOTE,
    NOTHING_FOUND,
    NOTHING_FOUND_ANYWHERE,
)
from harness_core.testing import ModelScript, Reply, ScriptedModel, ToolCallSpec, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.log_capture import failure_line, logged_line
from tests.support.memory_index_contract import (
    SAID_AT_MS,
    StubEmbedder,
    StubSparse,
    World,
)
from tests.unit.harness.assembly import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

PERSON = PartitionKey("person", w.ACTOR)
SEEDED = "the offsite venue is the Kestrel lodge"
RECALLED = "my badge number is 4471"
QUERY = "where is the offsite venue"


class NodeGate:
    """Node's ``/memories/packet`` route for the run: the parts its gate lets this run see, and the words it read."""

    def __init__(self, parts: dict[str, str], head: int) -> None:
        self.parts = parts
        self.allowed = set(parts)
        self.head = head
        self.calls: list[dict[str, Any]] = []
        self.status = 200
        self.outcome = "checked"
        # Whose words each part is; a part not named here is the person's.
        self.speakers: dict[str, str] = {}

    def log(self, name: str) -> HarnessLog:
        return HarnessLog.named(name)

    async def post(
        self, suffix: str, *, body: dict[str, Any], operation: str
    ) -> httpx.Response:
        assert (suffix, operation) == ("/memories/packet", "memory.packet")
        self.calls.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={})
        keys = body["contentKeys"]
        served = [
            {
                "contentKey": k,
                "text": self.parts[k],
                "saidAt": SAID_AT_MS,
                "speaker": self.speakers.get(k, "user"),
                "origin": "typed" if self.speakers.get(k, "user") == "user" else "unknown",
            }
            for k in keys
            if k in self.allowed
        ]
        return httpx.Response(
            200, json={"outcome": self.outcome, "seq": self.head, "parts": served}
        )


class _Embeddings:
    """The deployment's embedding model as the retrieval service hands it out (LangChain ``Embeddings``)."""

    def __init__(self) -> None:
        self._stub = StubEmbedder()

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._stub.embed(texts)

    async def aembed_query(self, text: str) -> list[float]:
        return await self._stub.embed_query(text)


class _Claimer:
    """The run claimer the inline claimer starts: the test claims the run itself, with the driver it was given."""

    built: dict[str, Any] = {}

    def __init__(self, **kwargs: Any) -> None:  # noqa: ANN401
        _Claimer.built = kwargs

    def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


class _NodeClaims:
    """Node's claim of an inline run: the run snapshot, the attempt's route and what this Node accepts."""

    def __init__(self, inner: Any, gate: NodeGate, accepts: frozenset[str] | None) -> None:  # noqa: ANN401
        self._inner = inner
        self._gate = gate
        self._accepts = accepts

    async def build(self, attempt: Any) -> Any:  # noqa: ANN401
        claim = dataclasses.replace(
            w.node_claim(attempt), attempt_route=self._gate, accepts=self._accepts
        )
        return await self._inner.build(claim)


@dataclasses.dataclass
class Stack:
    world: World
    services: w.Services
    gate: NodeGate
    service: InMemoryVectorDBService
    writes: list[str]
    accepts: frozenset[str] | None = None

    async def ask(
        self, monkeypatch: pytest.MonkeyPatch, *replies: Reply, input_text: str = QUERY
    ) -> tuple[ScriptedModelPort, Any]:
        port = ScriptedModelPort(
            ScriptedModel(ModelScript(id="b1i", turns=[Turn(reply=r) for r in replies]))
        )
        journal = w.pipeshub_journal(lease_ms=30_000)

        async def closed() -> None:
            return None

        journal.aclose = closed  # type: ignore[attr-defined]  # NodeJournal's, which the claimer closes

        async def no_live(_config: object) -> None:
            return None

        async def no_admission(*_: object) -> None:
            return None

        monkeypatch.setattr(inline_module, "NodeJournal", lambda **_: journal)
        monkeypatch.setattr(
            inline_module, "RedisLiveBus", SimpleNamespace(create=no_live)
        )
        monkeypatch.setattr(inline_module, "provider_admission", no_admission)
        monkeypatch.setattr(inline_module, "worker_live_layer", lambda *_, **__: None)
        monkeypatch.setattr(
            inline_module, "ContainerServices", lambda _container: self.services
        )
        monkeypatch.setattr(
            inline_module,
            "PipesHubRuntimeAssembler",
            functools.partial(
                PipesHubRuntimeAssembler, model_factory=w.model_factory(port)
            ),
        )
        monkeypatch.setattr(
            inline_module,
            "RunDriver",
            lambda *, assembler, **kw: RunDriver(
                assembler=_NodeClaims(assembler, self.gate, self.accepts), **kw
            ),
        )
        monkeypatch.setattr(inline_module, "RunClaimer", _Claimer)
        claimer = inline_module.InlineClaimer(
            SimpleNamespace(config_service=lambda: self.services.config)
        )
        await claimer._ensure()  # pyright: ignore[reportPrivateUsage]
        driver = _Claimer.built["driver"]
        journal.admit(
            "run-1",
            org_id=w.ORG,
            session_id="ses-1",
            spec=w.pinned_spec(tool_ids=[]),
            input_text=input_text,
        )
        _ = await driver.run_claimed(await w.claim_next(journal))
        await claimer.aclose()
        return port, journal


def _sent(port: ScriptedModelPort, call: int = 0) -> str:
    return json.dumps(
        [
            dataclasses.asdict(m) if dataclasses.is_dataclass(m) else str(m)
            for m in port.calls[call].messages
        ],
        default=str,
    )


@pytest.fixture
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    # One candidate: the packet takes the passage the request names, and leaves the other for recall_memories.
    monkeypatch.setenv("HARNESS_MEMORY_PACKET_CANDIDATES", "1")
    with w.deployment():
        yield


@pytest.fixture
async def stack(_deployment: None, monkeypatch: pytest.MonkeyPatch) -> Stack:
    services = w.Services()
    services.config.put(
        config_node_constants.AI_MODELS.value,
        {
            "embedding": [
                {
                    "provider": "stub",
                    "isDefault": True,
                    "configuration": {"model": "hash"},
                }
            ],
        },
    )
    service = InMemoryVectorDBService()
    world = World(service, "inline", config=services.config)
    world.org = w.ORG

    async def embeddings() -> _Embeddings:
        return _Embeddings()

    services.retrieval = SimpleNamespace(
        vector_db_service=service,
        collection_registry=world.registry,
        get_embedding_model_instance=embeddings,
    )

    async def sparse() -> StubSparse:
        return StubSparse()

    monkeypatch.setattr(sparse_embeddings, "get_default_sparse_embedder", sparse)
    world.authority.put(
        w.ORG, world.item(PERSON, 1, canonical_line=SEEDED, speaker="user", spans=())
    )
    world.authority.put(
        w.ORG, world.item(PERSON, 2, canonical_line=RECALLED, speaker="user", spans=())
    )
    await world.run(world.projector().catch_up(w.ORG, PERSON))
    await world.run(service.make_searchable(world.index.collection))
    gate = NodeGate(
        {"item-1": SEEDED, "item-2": RECALLED}, world.authority.head(w.ORG, PERSON)
    )
    writes: list[str] = []
    for name in (
        "upsert_points",
        "delete_points",
        "create_collection",
        "delete_collection",
    ):
        original = getattr(service, name, None)
        if original is not None:

            def spy(*a: Any, _name: str = name, _original: Any = original, **kw: Any) -> Any:  # noqa: ANN401
                writes.append(_name)
                return _original(*a, **kw)

            monkeypatch.setattr(service, name, spy)
    for name in ("set_config", "update_config", "create_config_if_absent", "compare_and_set_config", "delete_config"):
        method = getattr(services.config, name, None)
        if method is not None:

            def recorded(key: str, *a: Any, _method: Any = method, **kw: Any) -> Any:  # noqa: ANN401
                writes.append(key)
                return _method(key, *a, **kw)

            monkeypatch.setattr(services.config, name, recorded)
    return Stack(world, services, gate, service, writes)


def _recall(query: str) -> Reply:
    return Reply(
        tool_calls=[ToolCallSpec(name="recall_memories", args={"query": query})]
    )


async def test_b1i_an_inline_chat_run_gets_its_packet_through_node_s_gate_and_recall_serves_passages(
    stack: Stack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port, journal = await stack.ask(
        monkeypatch, _recall("badge number 4471"), Reply(text="Kestrel lodge.")
    )
    # The packet step ran and asked Node: a probe, then the candidate the index found.
    assert stack.gate.calls[0] == {"contentKeys": []}
    assert {"contentKeys": ["item-1"]} in stack.gate.calls
    # The seeded passage is in what the model was sent on its first call.
    assert SEEDED in _sent(port, 0)
    # recall_memories searched the same index and Node served it the other passage, through its tool path.
    assert any(
        c.get("via") == "tool" and "item-2" in c["contentKeys"]
        for c in stack.gate.calls
    )
    assert RECALLED in _sent(port, 1)
    # Search only: the inline path wrote nothing to the memory index or its marks.
    assert not [
        k
        for k in stack.writes
        if "memory" in k
        or "vectordb" in k
        or k in {"upsert_points", "create_collection", "delete_points", "delete_collection"}
    ]
    assert any(e.type == "run.completed" for e in journal.events("ses-1"))


async def test_b1i_recall_memories_leaves_out_a_passage_the_request_holds(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Control: the same query on a run whose request does not hold the passage serves it, in a successful search.
    port, _ = await stack.ask(monkeypatch, _recall("badge number 4471"), Reply(text="Noted."))
    (served,) = [m for m in port.calls[1].messages if isinstance(m, ToolMessage)]
    assert not served.is_error and RECALLED in str(served.content)
    # The assembler hands the kernel's request observer to recall: the run's input holds the passage word for word,
    # so the search succeeds and serves only what the request does not hold.
    port, _ = await stack.ask(
        monkeypatch, _recall("badge number 4471"), Reply(text="Noted."), input_text=RECALLED
    )
    (result,) = [m for m in port.calls[1].messages if isinstance(m, ToolMessage)]
    text = str(result.content)
    assert not result.is_error
    assert RECALLED not in text, "the request holds it: not memory"
    assert SEEDED in text, "the search still ran and served what the request does not hold"


async def test_b1i_recall_memories_on_an_inline_chat_run_serves_an_answer_node_allows_as_the_assistant_s(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Memory v2, answer passages, on the inline path: under a Node that names ``memory_packet_answers`` (a claim
    that accepts every feature does), the tool's search takes the person's answers too and the answer Node's gate
    allows reaches the model marked as the assistant's, under the rule for it; the pushed packet never nominates it."""
    from harness_core.memories.packet import ANSWER_RULE

    answer = "I suggested a green badge lanyard for the visitors"
    stack.world.authority.put(
        w.ORG, stack.world.item(PERSON, 3, canonical_line=answer, speaker="assistant", spans=())
    )
    await stack.world.run(stack.world.projector().catch_up(w.ORG, PERSON))
    await stack.world.run(stack.service.make_searchable(stack.world.index.collection))
    stack.gate.parts["item-3"] = answer
    stack.gate.allowed.add("item-3")
    stack.gate.speakers["item-3"] = "assistant"
    stack.gate.head = stack.world.authority.head(w.ORG, PERSON)
    port, _ = await stack.ask(monkeypatch, _recall("green badge lanyard"), Reply(text="A green lanyard."))
    assert any(c.get("via") == "tool" and "item-3" in c["contentKeys"] for c in stack.gate.calls)
    assert not any(c.get("via") != "tool" and "item-3" in c["contentKeys"] for c in stack.gate.calls)
    sent = _sent(port, 1)
    assert answer in sent and 'speaker=\\"assistant\\" origin=\\"answer\\"' in sent
    assert ANSWER_RULE.split(": it may be wrong")[0].split('"assistant"')[1] in sent


async def test_b1i_a_part_the_gate_does_not_allow_never_reaches_the_model(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack.gate.allowed = {"item-2"}  # item-1 forgotten, or not this person's to see
    port, _ = await stack.ask(
        monkeypatch, _recall("offsite venue Kestrel lodge"), Reply(text="I don't know.")
    )
    assert {"contentKeys": ["item-1"]} in stack.gate.calls, (
        "the index nominated it; only Node decides"
    )
    assert SEEDED not in _sent(port, 0) and SEEDED not in _sent(port, 1)


async def test_b1i_memory_that_cannot_be_checked_is_reported_as_such_never_as_none(
    stack: Stack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stack.gate.status = 503
    port, _ = await stack.ask(monkeypatch, _recall("offsite venue"), Reply(text="ok"))
    first, second = _sent(port, 0), _sent(port, 1)
    assert SEEDED not in first
    assert "could not be checked" in first and NONE_NOTE[:40] not in first, (
        "the packet says it could not check"
    )
    assert "check_unavailable" in second and CHECK_UNAVAILABLE_NOTE in second, (
        "recall_memories says so too"
    )
    assert (
        NOTHING_FOUND_ANYWHERE[:40] not in second and NOTHING_FOUND[:30] not in second
    )


async def test_b1i_an_index_that_cannot_be_searched_is_incomplete_within_the_step_s_deadline(
    stack: Stack,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A search that never answers: the step's deadline, not the store, ends the wait (a hang would hit the test's
    timeout), and the model is told memory could not be checked."""
    import asyncio

    monkeypatch.setattr(
        MemoryPacketStep.__init__,
        "__kwdefaults__",
        {**(MemoryPacketStep.__init__.__kwdefaults__ or {}), "deadline_s": 0.2},
    )

    async def hung(*_: object, **__: object) -> Any:  # noqa: ANN401
        await asyncio.Event().wait()

    monkeypatch.setattr(stack.service, "query_nearest_points", hung)
    with caplog.at_level(logging.WARNING):
        port, _ = await stack.ask(monkeypatch, Reply(text="ok"))
    _ = logged_line(caplog.records, logging.WARNING, "memory.packet_unavailable", "reason=deadline")
    assert SEEDED not in _sent(port, 0) and "could not be checked" in _sent(port, 0)


async def test_b1i_a_node_that_does_not_serve_the_packet_changes_nothing(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack.accepts = frozenset()  # HARNESS_MEMORY_PACKET off: Node binds no packet service and names no memory_packet
    port, _ = await stack.ask(monkeypatch, Reply(text="ok"))
    assert stack.gate.calls == []
    assert SEEDED not in _sent(port, 0)


async def test_b1i_a_bad_packet_setting_leaves_inline_chat_without_memory_never_without_chat(
    stack: Stack,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("HARNESS_MEMORY_PACKET_TOKENS", "lots")
    with caplog.at_level(logging.WARNING):
        port, _ = await stack.ask(monkeypatch, Reply(text="ok"))
    assert port.calls, "the run still ran"
    assert stack.gate.calls == [] and SEEDED not in _sent(port, 0)
    _ = failure_line(caplog.records, "memory_packet.settings_invalid", "internal", logging.ERROR, "lots")


async def test_b1i_a_shutdown_step_that_fails_still_closes_the_memory_authority_and_the_live_bus() -> None:
    claimer = inline_module.InlineClaimer(SimpleNamespace(config_service=lambda: None))
    failing, memory, live = AsyncMock(), AsyncMock(), AsyncMock()
    failing.aclose.side_effect = RuntimeError("journal")
    claimer._journal, claimer._live = failing, live  # type: ignore[assignment]
    claimer._memory = SimpleNamespace(authority=memory)  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="journal"):
        await claimer.aclose()
    memory.aclose.assert_awaited_once()
    live.aclose.assert_awaited_once()


async def test_b1i_a_search_before_the_first_projection_finds_nothing_and_makes_no_epoch(stack: Stack) -> None:
    epochs = stack.world.index._epochs  # pyright: ignore[reportPrivateUsage]
    await stack.services.config.delete_config(epochs._pointer(stack.world.index.collection))  # pyright: ignore[reportPrivateUsage]
    stack.writes.clear()
    found = await stack.world.index.nearest(w.ORG, PERSON, await StubEmbedder().embed_query(QUERY), limit=1)
    assert found.hits == [] and stack.writes == []
