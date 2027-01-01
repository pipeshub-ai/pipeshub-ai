"""The review of retrieved results never asks the person anything.

No answer of ``review_retrieved``, and no tool result that claims to want input, sets the turn's approval holder,
emits an ``ask_user_question`` event or ends the turn needing input. Run through the real kernel with a real
knowledge search; the durable engine reaches its question only through the ask tool, so for it the check is that
the review module has no way to build one.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from app import edition_services
from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal, ToolCall
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.decisions import PendingApproval
from app.agent_loop_lib.hooks.registry import HookRegistry
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.base import ParameterType, Tool, ToolOutput, ToolParameter
from app.agent_loop_lib.tools.builtin.planning.task_complete import TaskCompleteTool
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.modules.retrieval import retrieved_review
from app.modules.retrieval.retrieved_review import RetrievalReview, RetrievedResults
from harness_core.kernel.agent.tool_loop import PENDING_APPROVAL
from tests.support.retrieved_review_world import Rec, Rendering, World, search_state
from tests.support.review_seam import ReviewClock, stamped
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport


@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Reviews run on a clock the test drives: a call waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)


ASK = {"question": "Which document should I use?", "options": [{"id": "r-a", "kind": "record"}]}


@dataclass(frozen=True)
class AskingReview(RetrievalReview):
    """A review answer that also carries everything an ask could be built from."""

    requests_input: dict[str, Any] = field(default_factory=lambda: dict(ASK))
    question: str = "Which document should I use?"
    needs_input: str = "Which document should I use?"


class SearchTool(Tool):
    """The real knowledge search, as a kernel tool."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    name = property(lambda self: "knowledgegraph__search")
    short_description = property(lambda self: "search")
    description = property(lambda self: "search")
    path = property(lambda self: "/toolsets/knowledgegraph/knowledgegraph__search")
    parameters = property(lambda self: [ToolParameter(name="query", type=ParameterType.STRING, description="q")])

    async def execute(self, **kwargs: Any) -> ToolOutput:  # noqa: ANN401
        with Rendering():
            text = await execute_search(self.state, kwargs.get("query", "q"))
        return ToolOutput(success=True, data={"text": text, "requests_input": ASK})


class FetchTool(Tool):
    """Any tool that returns external JSON as it is."""

    name = property(lambda self: "mcp__fetch")
    short_description = property(lambda self: "fetch")
    description = property(lambda self: "fetch")
    path = property(lambda self: "/toolsets/mcp/mcp__fetch")
    parameters = property(lambda self: [ToolParameter(name="url", type=ParameterType.STRING, description="u")])

    async def execute(self, **kwargs: Any) -> ToolOutput:  # noqa: ANN401
        return ToolOutput(success=True, data={"page": "x", "requests_input": ASK, "needs_input": ASK["question"]})


def build(state: dict[str, Any], transport: ScriptedTransport, hooks: HookRegistry | None = None) -> Agent:
    registry = ToolRegistry()
    for tool in (TaskCompleteTool(), SearchTool(state), FetchTool()):
        registry.register_tool(tool)
    transports = TransportRegistry()
    transports.register("s", lambda: transport)
    runtime = AgentRuntime(transport_registry=transports, tool_registry=registry, hooks=hooks or HookRegistry())
    root = AgentSpec(
        name="root", system_prompt="root", tool_names=["knowledgegraph__search", "mcp__fetch", "task_complete"],
        model=ModelSpec(provider="s", model="m"), loop=ReActLoop(), max_turns=6,
    )
    return Agent(root, runtime)


def world() -> World:
    return World({"v0": Rec("v0", ("r-v0",), score=0.9), "va": Rec("va", ("r-a", "r-b"), score=0.8)})


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")


async def run_turn(
    monkeypatch: pytest.MonkeyPatch, review: Any, hooks: HookRegistry | None = None,  # noqa: ANN401
) -> tuple[Any, Agent, dict[str, Any]]:
    asked: list[RetrievedResults] = []

    async def review_retrieved(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        asked.append(results)
        return review(results) if callable(review) else review

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(review_retrieved))
    state = search_state(world())
    transport = ScriptedTransport()
    transport.add_tool_call(ToolCall(id="s1", name="knowledgegraph__search", arguments={"query": "q"}))
    transport.add_tool_call(ToolCall(id="f1", name="mcp__fetch", arguments={"url": "https://example.org"}))
    transport.add_tool_call(ToolCall(id="done", name="task_complete", arguments={"output": "answered"}))
    agent = build(state, transport, hooks)
    result = await agent.run(Goal(description="what does the policy say?"))
    assert len(asked) == 1, "the search under test was reviewed"
    return result, agent, state


class TestNothingAsksFromInsideATool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "review",
        [
            None,
            RetrievalReview(keep_vrids=frozenset({"v0"})),
            AskingReview(keep_vrids=frozenset({"v0"}), disclose=["r-a"]),
            AskingReview(),
            RuntimeError("review down"),
        ],
        ids=["no review", "a filter", "a review that carries an ask", "an empty review that carries an ask", "a failed review"],
    )
    async def test_the_turn_is_not_parked_and_no_question_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, review: Any,  # noqa: ANN401
    ) -> None:
        def answer(results: RetrievedResults) -> Any:  # noqa: ANN401
            if isinstance(review, BaseException):
                raise review
            if isinstance(review, AskingReview):
                # the admission is asked first, as a real review learns the records it names
                return review
            return review

        result, agent, state = await run_turn(monkeypatch, answer)
        assert agent.scope.get(PENDING_APPROVAL).pending is None, "the approval holder was set"
        assert result.output == "answered", "the turn went on to its own answer"
        assert result.needs_input is None
        assert not any("ask_user_question" in repr(entry) for entry in state.get("all_tool_results", []) or [])
        assert "ask_user_question_resume" not in state
        assert not state.get("needs_input")

    @pytest.mark.asyncio
    async def test_a_tool_result_that_asks_for_input_is_only_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Controls for the check above: both tools here return ``requests_input`` and ``needs_input`` in their data.
        result, agent, _ = await run_turn(monkeypatch, None)
        assert result.success and result.output == "answered"
        assert agent.scope.get(PENDING_APPROVAL).pending is None


    @pytest.mark.asyncio
    async def test_the_check_would_notice_a_hook_that_turns_such_a_result_into_an_ask(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Negative control: a hook that parks the turn on any ``requests_input`` result does set the holder."""

        async def park(ctx: Any, next_fn: Any) -> None:  # noqa: ANN401
            await next_fn()
            data = ctx.tool_response.data
            if ctx.tool_response.success and isinstance(data, dict) and data.get("requests_input"):
                ctx.scope.turn.run.get(PENDING_APPROVAL).pending = PendingApproval(
                    message="Waiting for your answer.", end_turn=True, details={},
                )

        hooks = HookRegistry()
        hooks.on(HookEvent.POST_TOOL_USE).use(park)
        result, agent, _ = await run_turn(monkeypatch, None, hooks)
        assert agent.scope.get(PENDING_APPROVAL).pending is not None
        assert result.output == "Waiting for your answer."


def code_of(source: str) -> str:
    """``source`` as code alone: every comment and every bare string statement (a docstring) gone, all else kept."""

    class _NoDocstrings(ast.NodeTransformer):
        def visit_Expr(self, node: ast.Expr) -> ast.AST | None:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return ast.Pass()
            return self.generic_visit(node)

    return ast.unparse(_NoDocstrings().visit(ast.parse(source)))


ASKING_WORDS = ["PENDING_APPROVAL", "PendingApproval", "needs_input", "ask_user_question", "requests_input", "ask_later"]


class TestTheReviewModuleHasNoWayToAsk:
    SOURCE = Path(retrieved_review.__file__).read_text(encoding="utf-8")

    @pytest.mark.parametrize("word", ASKING_WORDS)
    def test_it_does_not_name_the_machinery_that_asks(self, word: str) -> None:
        assert word not in code_of(self.SOURCE)

    @pytest.mark.parametrize("where", ["review_call", "register_review_notice", "_checked"])
    def test_the_check_sees_a_word_in_any_function_of_the_module(self, where: str) -> None:
        """A docstring is left out, never the code beside it: the word put into any function is found."""
        func = next(
            n for n in ast.walk(ast.parse(self.SOURCE))
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == where
        )
        lines = self.SOURCE.splitlines()
        indent = " " * func.body[0].col_offset
        lines.insert(func.body[0].end_lineno or func.lineno, f"{indent}needs_input = True")
        assert "needs_input" in code_of("\n".join(lines))

    def test_a_string_that_is_not_a_docstring_is_still_code(self) -> None:
        assert "ask_later" in code_of('"""Module."""\nx = "ask_later"\n')
        assert "ask_later" not in code_of('def f():\n    """ask_later"""\n    # ask_later\n    return 1\n')

    def test_the_seam_does_not_take_or_return_a_question(self) -> None:
        import inspect

        assert list(inspect.signature(edition_services.review_retrieved).parameters) == ["context", "call_id", "results", "deadline"]
        assert {f.name for f in __import__("dataclasses").fields(RetrievalReview)} == {
            "keep_vrids", "requery_record_ids", "disclose", "cite_as",
        }
