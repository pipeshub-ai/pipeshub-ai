"""A call a PreToolUse hook refused ran nothing: the durable run shows its step blocked with the hook's reason, as
the legacy loop's ``TOOL_BLOCKED`` does, never as a failed call (ask_user_question's "look first" gate read as
"Ask user question failed." on every harness run that asked)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.types import ToolResult
from harness_core.kernel.durable import ToolContext, classify_tool_effect
from harness_core.kernel.hooks.events import HookEvent
from harness_core.kernel.hooks.registry import HookRegistry
from harness_core.tools.base import ParameterType, Tag, ToolParameter
from harness_core.tools.decorators import tool
from harness_core.tools.durable_port import RegistryToolPort
from harness_core.tools.executor import ToolExecutor
from harness_core.tools.registry import ToolRegistry
from harness_core.tools.toolset import ToolsetBuilder

if TYPE_CHECKING:
    from harness_core.kernel.hooks.middleware.context import ToolCallContext

_CTX = ToolContext("run1", "org1", "t1.0", "a1", "org1:run1:t1.0")
_REASON = "Not asked yet: look the answer up first."
_Q = [ToolParameter(name="q", type=ParameterType.STRING, description="Question", required=True)]


class _Ask:
    def __init__(self) -> None:
        self.asked: list[str] = []

    @tool(path="/tools/ask/question", short_description="a", description="Ask the user.", parameters=_Q)
    async def question(self, q: str) -> str:
        self.asked.append(q)
        return "asked"

    @tool(path="/tools/ask/broken", short_description="b", description="Fails.", parameters=[])
    async def broken(self) -> str:
        raise RuntimeError("boom")


def _setup() -> tuple[ToolRegistry, HookRegistry, _Ask]:
    registry = ToolRegistry()
    ask = _Ask()
    ToolsetBuilder(ask, name="ask", description="Ask", path_prefix="/tools/ask").register_into(registry)
    hooks = HookRegistry()

    async def look_first(ctx: ToolCallContext, next_fn) -> None:
        if ctx.tool_path == "/tools/ask/question":
            ctx.deny(_REASON)
            return
        await next_fn()

    hooks.on(HookEvent.PRE_TOOL_USE).use(look_first)
    return registry, hooks, ask


async def test_the_executor_marks_a_hook_s_refusal_as_denied() -> None:
    registry, hooks, ask = _setup()
    result = await ToolExecutor(registry, hooks).call_tool(ToolCall(id="c1", name="ask__question", arguments={"q": "x"}))
    # The model reads the hook's reason as an error result, as before; nothing ran.
    assert (result.is_error, result.content, result.denied, ask.asked) == (True, _REASON, True, [])
    failed = await ToolExecutor(registry, hooks).call_tool(ToolCall(id="c2", name="ask__broken", arguments={}))
    assert (failed.is_error, failed.denied) == (True, False)


async def test_the_mark_is_never_dumped() -> None:
    result = ToolResult(tool_call_id="c1", name="t", content="r", is_error=True, denied=True)
    assert "denied" not in result.model_dump()


async def test_the_durable_port_gives_a_refusal_no_failure_code_and_presents_it_denied() -> None:
    registry, hooks, _ = _setup()
    seen: list[ToolResult] = []

    async def present(call: ToolCall, result: ToolResult) -> tuple:
        seen.append(result)
        return ()

    effects = {n: classify_tool_effect(n, [Tag("category", "read")]) for n in ("ask__question", "ask__broken")}
    port = RegistryToolPort(registry, effects, hooks=hooks, present=present)

    refused = await port.execute(ToolCall(id="c1", name="ask__question", arguments={"q": "x"}), _CTX)
    assert (refused.status, refused.error_code, refused.content) == ("error", None, _REASON)
    assert seen[-1].denied

    failed = await port.execute(ToolCall(id="c2", name="ask__broken", arguments={}), _CTX)
    assert (failed.status, failed.error_code) == ("error", "failed")
    assert not seen[-1].denied
