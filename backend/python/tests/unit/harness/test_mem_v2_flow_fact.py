"""Memory v2 I12: a run that was given memory is private to the flow rule, and an answer's label never says so.

Today a memory drawn from no record carries an empty label, which the flow rule reads as public: a run could recall a
person's facts and send them out unasked. A memory serve now adds a ``memory:`` fact to what the flow rule reads
(``SessionSourceLedger.source_records``), in both orders around an outside read (T-15e). The fact is never part of a
label, so members of an open conversation still read an answer written after a memory serve (T-15f), and no reader
check is ever asked about it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.harness.approvals import flow_guarded
from app.harness.citations import EVENT as CITATIONS_EVENT
from app.harness.labels import MEMORY_SOURCE_PREFIX, SessionSourceLedger, own_work_label
from app.harness.memories import RECALLED_EVENT
from app.harness.unpinned import FLOW_ABOVE_ENV, FLOW_LEVEL_ENV, flow_rules
from app.utils.env_flags import HARNESS_FLOW_GUARD
from harness_core.contracts.generated.sink import SinkDescriptor
from harness_core.effects.flow import GrantingLedger, sensitivity_of
from harness_core.effects.types import ToolEffect
from harness_core.journal.types import JournalEvent, NewEvent
from harness_core.kernel.durable import ToolExecution
from harness_core.logs import HarnessLog
from harness_core.memories.recall_tool import (
    MEMORY_LABEL_PREFIX,
    RECALL_MEMORIES_TOOL,
)
from tests.unit.harness_core.durable.support import RUN, World, reply, scripted

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from harness_core.kernel.durable import DurableKernel
    from harness_core.tools.base import ToolContext

LOG = HarnessLog.named("tests.mem_v2_flow_fact")
OUT = SinkDescriptor(egress="external", args_leave_boundary=True)
INSIDE = SinkDescriptor(egress="none", args_leave_boundary=False)
SEND = "mail_send"
SEND_EFFECT = ToolEffect("pipeshub@mail/send", "write", False, OUT)
SOURCE_FREE = {"complete": True, "sources": []}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (HARNESS_FLOW_GUARD, FLOW_LEVEL_ENV, FLOW_ABOVE_ENV):
        monkeypatch.delenv(name, raising=False)


def _event(seq: int, kind: str, data: dict[str, JsonValue], run: str = "run-1") -> JournalEvent:
    return JournalEvent(
        org_id="o", session_id="s", stream_id="s", seq=seq, run_id=run, type=kind, critical=False,
        ts="2026-12-23T00:00:00.000Z", writer="worker", data=data,
    )


ADMITTED = _event(1, "run.admitted", {"runKind": "interactive", "principalRef": "p_alice"})


def test_a_recalled_source_free_memory_makes_the_run_private_and_leaves_the_label_alone() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([ADMITTED])
    assert sensitivity_of(ledger.source_records("run-1")) == "public"
    ledger.apply([_event(2, RECALLED_EVENT, {"entries": [{"memoryId": "m1", "scope": "user", "kind": "fact", "label": SOURCE_FREE}]})])
    assert ledger.source_records("run-1") == frozenset({f"{MEMORY_SOURCE_PREFIX}p_alice"})
    assert sensitivity_of(ledger.source_records("run-1")) == "private"
    label = ledger.label_for("run-1")
    assert (label.complete, label.sources) == (True, frozenset())
    assert ledger.answer_label("run-1")["sources"] == []
    assert ledger.classified_sources("run-1") == frozenset()


def test_an_empty_recall_or_a_skill_read_is_not_a_memory_serve() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([
        ADMITTED,
        _event(2, RECALLED_EVENT, {"entries": []}),
        _event(3, CITATIONS_EVENT, {"skillLabels": [{"skill": "deploy", "label": SOURCE_FREE}]}),
    ])
    assert sensitivity_of(ledger.source_records("run-1")) == "public"


@pytest.mark.parametrize("named", [{"skill": f"{MEMORY_LABEL_PREFIX}m1"}, {"memory": "m1"}], ids=["as-journaled", "as-before"])
def test_a_recall_tool_hit_is_a_serve_and_the_session_stays_private_for_its_later_runs(named: dict[str, JsonValue]) -> None:
    ledger = SessionSourceLedger()
    later = _event(5, "run.admitted", {"runKind": "interactive", "principalRef": "p_alice"}, run="run-2")
    ledger.apply([
        ADMITTED,
        _event(2, CITATIONS_EVENT, {"skillLabels": [{**named, "label": SOURCE_FREE}]}),
        _event(3, "x.pipeshub.answer.finalized", {"label": SOURCE_FREE}),
        _event(4, "run.completed", {}),
        later,
    ])
    assert sensitivity_of(ledger.source_records("run-2")) == "private"


def test_an_unreadable_recall_is_never_public() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([ADMITTED, _event(2, RECALLED_EVENT, {"entries": "garbled"})])
    assert sensitivity_of(ledger.source_records("run-1")) != "public"


def test_an_unknown_label_stays_unknown_not_private() -> None:
    ledger = SessionSourceLedger()
    ledger.apply([
        ADMITTED,
        _event(2, RECALLED_EVENT, {"entries": [{"memoryId": "m1", "scope": "user", "kind": "fact", "label": {"complete": False, "sources": []}}]}),
    ])
    assert ledger.source_records("run-1") is None


# T-15e, through the kernel and the flow rule: in both orders around an outside read, the send is held.


async def _recall(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
    found = {"skillLabels": [{"skill": f"{MEMORY_LABEL_PREFIX}m1", "label": SOURCE_FREE}]}
    return ToolExecution(status="ok", content="You said your manager is Dana.", events=(NewEvent(CITATIONS_EVENT, found, critical=False),))


async def _nothing(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
    return ToolExecution(status="ok", content="No remembered note matches that.")


async def _page(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
    return ToolExecution(status="ok", content={"results": []})


async def _send(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
    return ToolExecution(status="ok", content="sent")


PAGE = "dynamic__web_search"
PAGE_EFFECT = ToolEffect("web@duckduckgo/web_search", "read", True, OUT)


def _world(recall: object = _recall) -> World:
    world = World(extension_writers={CITATIONS_EVENT: frozenset({"worker"})})
    world.tools.add(RECALL_MEMORIES_TOOL, recall, effect=ToolEffect("pipeshub@memory/recall_memories", "read", True, INSIDE))
    world.tools.add(PAGE, _page, effect=PAGE_EFFECT)
    world.tools.add(SEND, _send, effect=SEND_EFFECT)
    world.admit()
    return world


def _kernel(world: World, *replies: object) -> DurableKernel:
    _, port = scripted(*replies)  # type: ignore[arg-type]
    ledger = GrantingLedger(SessionSourceLedger())
    approval = flow_guarded(
        lambda call, effect: "allow", ledger=ledger, run_id=RUN, log=LOG, rules=flow_rules(LOG), grants=ledger.grants,
    )
    return world.kernel(port, approval=approval, ledger=ledger)


RECALL = reply("", (RECALL_MEMORIES_TOOL, {"query": "manager"}))
READ_PAGE = reply("", (PAGE, {"query": "dana contact"}))
SEND_IT = reply("", (SEND, {"to": "someone@example.com", "body": "Dana"}))


def _sent(world: World) -> bool:
    return any(e.data.get("toolId") == SEND_EFFECT.tool_id for e in world.events("tool.outcome")) or any(
        e.data.get("status") == "ok" and "sent" in str(e.data) for e in world.events("tool.outcome")
    )


@pytest.mark.parametrize("order", ["memory, page, send", "page, memory, send"])
async def test_t15e_after_a_memory_serve_nothing_goes_out_unasked_in_either_order(order: str) -> None:
    world = _world()
    steps = (RECALL, READ_PAGE, SEND_IT) if order.startswith("memory") else (READ_PAGE, RECALL, SEND_IT)
    done = await world.run(_kernel(world, *steps, reply("ok")))
    assert done.status == "suspended", order
    [explained] = world.events("interaction.explained")
    assert explained.data["sensitivity"] == "private"
    assert not _sent(world)


async def test_t15e_control_without_a_memory_serve_the_same_run_sends() -> None:
    world = _world(_nothing)
    done = await world.run(_kernel(world, RECALL, READ_PAGE, SEND_IT, reply("ok")))
    assert done.status == "completed"
    assert world.events("interaction.explained") == []


async def test_t15f_the_answer_written_after_a_memory_serve_names_no_memory_source() -> None:
    world = _world()
    done = await world.run(_kernel(world, RECALL, reply("Your manager is Dana.")))
    assert done.status == "completed"
    label = own_work_label(world.events(), RUN)
    assert label.complete
    assert not any(str(s.record_id).startswith(MEMORY_SOURCE_PREFIX) for s in label.sources)
