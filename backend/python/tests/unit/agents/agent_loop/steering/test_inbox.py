"""`SteerInbox` / `SteerRegistry` (`app/agents/agent_loop/steering`): who may steer a run, order, the cap."""

from __future__ import annotations

from app.agents.agent_loop.cancellation.registry import RunOwner
from app.agents.agent_loop.steering import (
    MAX_STEERED_PER_RUN,
    SteeredInput,
    SteerRegistry,
)


def _owner(user_id: str = "u1", org_id: str = "o1", conversation_id: str | None = "c1") -> RunOwner:
    return RunOwner(user_id=user_id, org_id=org_id, conversation_id=conversation_id)


def _item(n: int) -> SteeredInput:
    return SteeredInput(id=f"m{n}", text=f"question {n}")


def test_unknown_run_is_not_active() -> None:
    assert SteerRegistry().steer("run", _owner(), _item(1)) == "not_active"


async def test_owner_steer_is_accepted_and_read_in_order_once() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    assert registry.steer("run", _owner(), _item(1)) == "accepted"
    assert registry.steer("run", _owner(), _item(2)) == "accepted"

    assert [i.id for i in await inbox.drain()] == ["m1", "m2"]
    assert await inbox.drain() == []
    assert inbox.read_ids == ["m1", "m2"]


async def test_other_user_org_or_conversation_is_forbidden_and_nothing_is_queued() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    for stranger in (_owner(user_id="u2"), _owner(org_id="o2"), _owner(conversation_id="c2")):
        assert registry.steer("run", stranger, _item(1)) == "forbidden"
    assert await inbox.drain() == []


async def test_a_run_takes_no_more_than_the_cap_counting_what_was_read() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    for n in range(MAX_STEERED_PER_RUN):
        assert registry.steer("run", _owner(), _item(n)) == "accepted"
        if n == 1:
            await inbox.drain()
    assert registry.steer("run", _owner(), _item(99)) == "full"


def test_a_finished_run_takes_nothing_and_a_late_put_is_refused() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    registry.unregister("run")
    assert registry.steer("run", _owner(), _item(1)) == "not_active"
    assert inbox.put(_item(2)) is False


async def test_the_client_is_told_which_questions_were_read_but_only_when_some_were() -> None:
    told: list[list[str]] = []

    async def announce(read: list[SteeredInput]) -> None:
        told.append([i.id for i in read])

    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    inbox.announce = announce
    await inbox.drain()
    registry.steer("run", _owner(), _item(1))
    registry.steer("run", _owner(), _item(2))
    await inbox.drain()
    assert told == [["m1", "m2"]]


async def test_each_question_read_gets_its_number_in_the_run_across_reads() -> None:
    registry = SteerRegistry()
    inbox = registry.register("run", _owner())
    registry.steer("run", _owner(), _item(1))
    registry.steer("run", _owner(), _item(2))
    assert [i.seq for i in await inbox.drain()] == [1, 2]
    registry.steer("run", _owner(), _item(3))
    assert [i.seq for i in await inbox.drain()] == [3]
