"""``tool.call.completed``: one platform event per tool call from ``ToolExecutor.call_tool``, with the registered
tool's name, how the call ended and how long it took, and never an argument or an output."""

from __future__ import annotations

import pytest

from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.tools.base import ToolOutput
from app.agent_loop_lib.tools.executor import ToolExecutor
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.core import org_context
from app.platform_events import catalog
from tests.support.platform_event_capture import captured_events, facts
from tests.unit.agent_loop_lib.tools.test_executor_invocation_journal import (
    _Journal,
    _scope,
)
from tests.unit.agent_loop_lib.tools.test_executor_logging import (
    _call,
    _clock,
    _Decide,
    _executor,
    _raises,
    _returns,
    _Tool,
)

pytestmark = pytest.mark.asyncio

SECRET = "SEEDED-argument-text"
OUTPUT = "SEEDED-output-text"
FIELDS = set(catalog.EVENTS["tool.call.completed"].fields)


async def test_a_call_is_announced_with_its_tool_and_outcome_and_no_argument_or_output() -> None:
    executor = _executor(_Tool(_returns(ToolOutput(success=True, data=OUTPUT))))
    with captured_events("tool.call.completed") as events, org_context.for_org("org_a", job="test"):
        await executor.call_tool(_call(q=SECRET))

    (call,) = facts(events, "tool.call.completed")
    assert set(call) == FIELDS
    assert (call["tool"], call["kind"], call["outcome"], call["org_id"]) == ("probe__run", "builtin", "success", "org_a")
    assert 0 <= call["duration_seconds"] < 5
    assert SECRET not in repr(call) and OUTPUT not in repr(call) and "call-1" not in repr(call)


async def test_a_failed_tool_and_one_that_raised_are_failures() -> None:
    with captured_events("tool.call.completed") as events:
        await _executor(_Tool(_returns(ToolOutput(success=False, error="no")))).call_tool(_call())
        await _executor(_Tool(_raises(KeyError(SECRET)))).call_tool(_call())

    assert [call["outcome"] for call in facts(events, "tool.call.completed")] == ["failure", "failure"]
    assert SECRET not in repr(events)


async def test_a_failure_is_announced_with_its_code_and_a_success_with_none() -> None:
    with captured_events("tool.call.completed") as events:
        for output in (
            ToolOutput(success=False, error=OUTPUT, error_code="not_found"),
            ToolOutput(success=False, error=OUTPUT),
            ToolOutput(success=True, data=OUTPUT),
        ):
            await _executor(_Tool(_returns(output))).call_tool(_call())
        await _executor(_Tool(_raises(TimeoutError(SECRET)))).call_tool(_call())
        await _executor(_Tool(_returns(ToolOutput(success=True)))).call_tool(_call(nope=1))

    codes = [call["error_code"] for call in facts(events, "tool.call.completed")]
    assert codes == ["not_found", "failed", None, "timeout", "invalid_call"]
    assert OUTPUT not in repr(events) and SECRET not in repr(events)


async def test_a_failure_the_journal_could_not_keep_has_no_code() -> None:
    """The call raises then, and a call that raised has no code."""
    class _Full(_Journal):
        async def finish(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("no space left")

    executor = _executor(_Tool(_returns(ToolOutput(success=False, error=OUTPUT, error_code="not_found"))))
    executor._invocation_journal = _Full()  # type: ignore[assignment]
    with captured_events("tool.call.completed") as events, pytest.raises(OSError):
        await executor.call_tool(_call(), scope=_scope())

    (call,) = facts(events, "tool.call.completed")
    assert (call["outcome"], call["error_code"]) == ("failure", None)


async def test_a_name_the_model_made_up_is_not_kept() -> None:
    with captured_events("tool.call.completed") as events:
        await _executor().call_tool(_call(name="made_up_" + SECRET))

    (call,) = facts(events, "tool.call.completed")
    assert (call["tool"], call["kind"], call["outcome"]) == ("unregistered", None, "failure")
    assert SECRET not in repr(call)


@pytest.mark.parametrize("success", [True, False])
async def test_a_retired_tool_called_by_its_exact_name_keeps_its_name_and_kind(success: bool) -> None:
    registry = ToolRegistry()
    registry.register_hidden_tool(_Tool(_returns(ToolOutput(success=success, data="ok", error="no")), name="probe__old"))
    with captured_events("tool.call.completed") as events:
        await ToolExecutor(registry).call_tool(_call(name="probe__old"))

    (call,) = facts(events, "tool.call.completed")
    assert (call["tool"], call["kind"], call["outcome"]) == ("probe__old", "builtin", "success" if success else "failure")


async def test_a_denied_call_is_skipped() -> None:
    kernel = _Decide.kernel(HookEvent.PRE_TOOL_USE, lambda ctx: ctx.deny("no"))
    with captured_events("tool.call.completed") as events:
        await _executor(_Tool(_returns(ToolOutput(success=True, data="ok"))), kernel=kernel).call_tool(_call())

    assert [call["outcome"] for call in facts(events, "tool.call.completed")] == ["skipped"]


async def test_the_clock_is_not_read_for_it_when_nobody_listens() -> None:
    with _clock(10.0, 11.5):  # the two readings of the call's own duration, and no third
        await _executor(_Tool(_returns(ToolOutput(success=True, data="ok")))).call_tool(_call())
