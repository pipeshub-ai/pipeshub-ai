"""Only words a tool marked with ``public_error`` reach the person; nothing else of a failure does."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, override
from unittest.mock import AsyncMock, MagicMock

from app.agents.actions.code_graph.neighbours import get_neighbour_impl
from app.agents.actions.code_graph.search import search_code_impl
from app.agents.agent_loop.public_error import PUBLIC_ERROR_KEY, public_error
from app.agents.agent_loop.tool_adapter import _to_tool_output
from app.harness.presentation import PipesHubPresenter
from harness_core.kernel.agent.tool_loop import RESULT_PREVIEW_CHARS
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.core.types import ToolResult
from harness_core.tools.base import (
    Tool,
    ToolOutput,
    ToolParameter,
)
from harness_core.tools.errors import ToolValidationError
from harness_core.tools.executor import ToolExecutor
from harness_core.tools.registry import ToolRegistry
from tests.unit.agents.agent_loop.test_errux_legacy_tool_failure import (
    DETAIL,
    _failed_end,
    _read_code,
)

if TYPE_CHECKING:
    import pytest

GHP = "ghp_" + "a" * 36


async def _shown(result: ToolResult) -> dict[str, Any]:
    context = SimpleNamespace(tool_state={}, root_agent_spec=None, conversation_id=None)
    call = ToolCall(id=result.tool_call_id, name=result.name, arguments={"query": "q"})
    events = await PipesHubPresenter(context, ToolRegistry()).result(call, result)
    return next(e for e in events if e.type == "x.pipeshub.tool.result_presented").data


class TestOnlyTheTopLevelTrueMarkerIsPublic:
    """Only ``public_error``'s top-level ``True`` marker on a string error makes a failure's words public."""

    async def test_a_marker_that_is_only_truthy_is_not_public(self) -> None:
        """A marker that is only truthy (1, "true") does not open the stream: ``is True`` only."""
        for marker in (1, "true", [1]):
            payload, frame, part, _ = await _failed_end(_read_code({"error": DETAIL, PUBLIC_ERROR_KEY: marker}))
            assert (payload["content"], frame["content"], part["resultPreview"]) == ("", "", "")
            assert frame["errorCode"] == "failed"

    async def test_a_marked_error_that_is_not_a_string_is_not_public(self) -> None:
        """A marked dict whose ``error`` is a dict, list or number shows nothing (it could hold anything)."""
        for error in ({"msg": DETAIL}, [DETAIL], 42):
            output = _to_tool_output((False, json.dumps({"error": error, PUBLIC_ERROR_KEY: True})))
            assert (output.success, output.public_reason, output.error_code) == (False, None, None)

    def test_a_marker_only_in_a_nested_dict_is_not_public(self) -> None:
        """Only the top-level marker counts: a marked dict nested in another result is not the tool's own word."""
        output = _to_tool_output((False, json.dumps({"error": DETAIL, "inner": public_error("x")})))
        assert output.public_reason is None

    def test_the_marker_spelled_inside_the_error_text_is_not_public(self) -> None:
        """Text that merely spells the marker (an echoed body) is not the marker."""
        output = _to_tool_output((False, json.dumps({"error": f'{DETAIL} {{"{PUBLIC_ERROR_KEY}": true}}'})))
        assert output.public_reason is None

    def test_a_marked_result_that_succeeded_stays_a_success_without_the_marker(self) -> None:
        """A tuple saying success wins over the marker, and the model never reads the marker."""
        output = _to_tool_output((True, json.dumps({**public_error("x"), "rows": [1]})))
        assert (output.success, output.public_reason, output.error_code) == (True, None, None)
        assert PUBLIC_ERROR_KEY not in json.dumps(output.data)

    def test_a_plain_non_json_string_failure_is_not_public(self) -> None:
        """A string failure that is not JSON has no marker: unchanged from before."""
        output = _to_tool_output((False, f"error: {DETAIL}"))
        assert (output.success, output.public_reason, output.error_code) == (False, None, None)


class TestWhatThePersonReadsOfAMarkedFailure:
    """A marked failure on the live frame, the saved chat and the model's tool message."""

    async def test_a_secret_inside_a_marked_message_is_masked_everywhere_the_person_reads(self) -> None:
        """A token in marked words is masked on the live frame and the saved part (executor masks ``public_reason``)."""
        payload, frame, part, _ = await _failed_end(_read_code(public_error(f"bad token {GHP}")))
        assert GHP not in repr((payload, frame, part))
        assert frame["content"].startswith("bad token ")
        assert frame["content"] == part["resultPreview"], "live frame and saved chat agree"

    async def test_a_very_long_marked_message_is_bounded_on_the_frame_and_the_saved_part(self) -> None:
        """A huge marked message (read.py echoes the model's ``lines``) is cut to the preview bound everywhere."""
        payload, frame, part, _ = await _failed_end(_read_code(public_error("x" * 200_000 + "TAIL")))
        for shown in (payload["content"], frame["content"], part["resultPreview"]):
            assert len(shown) <= RESULT_PREVIEW_CHARS
            assert "TAIL" not in shown

    async def test_the_model_still_reads_every_field_of_a_marked_failure(self) -> None:
        """The model's tool message keeps the whole result (extra fields too), minus only the marker."""
        _, _, _, transport = await _failed_end(_read_code({**public_error("bad edge"), "valid": ["CALLS", "IMPORTS"]}))
        seen = repr(transport.calls[1])
        assert "bad edge" in seen and "IMPORTS" in seen
        assert PUBLIC_ERROR_KEY not in seen


class TestDurablePresenterPublicReason:
    """The durable (v2) presenter and the journal keep ``public_reason`` as the legacy path does."""

    async def test_only_the_public_reason_is_shown_and_it_is_bounded(self) -> None:
        """Durable presenter: a long public reason is cut like legacy's, and the detail never shows."""
        failed = ToolResult(
            tool_call_id="t1.0", name="web_search", content=DETAIL, is_error=True, error_code="invalid_call",
            public_reason="y" * 10_000,
        )
        shown = await _shown(failed)
        assert shown["status"] == "failed"
        assert len(shown["content"]) <= RESULT_PREVIEW_CHARS
        assert DETAIL not in repr(shown)

    async def test_a_public_reason_on_a_success_or_a_hook_refusal_is_ignored(self) -> None:
        """A stray ``public_reason`` never replaces a success's preview or a refusal's reason."""
        ok = ToolResult(tool_call_id="t1.0", name="web_search", content="3 results", public_reason="nope")
        refused = ToolResult(
            tool_call_id="t1.0", name="web_search", content="look first", is_error=True, denied=True, public_reason="nope",
        )
        assert (await _shown(ok))["content"] == "3 results"
        assert ((await _shown(refused))["status"], (await _shown(refused))["content"]) == ("blocked", "look first")

    def test_public_reason_survives_the_journal_round_trip(self) -> None:
        """A ToolResult reloaded from its JSON (checkpoint/replay) keeps ``public_reason``: reload matches live."""
        tr = ToolResult(tool_call_id="c", name="t", content=DETAIL, is_error=True, error_code="invalid_call",
                        public_reason="bad range")
        assert ToolResult.model_validate(tr.model_dump(mode="json")).public_reason == "bad range"


class _Tool(Tool):
    def __init__(self, validate_exc: Exception | None = None, execute_exc: Exception | None = None) -> None:
        self._validate_exc = validate_exc
        self._execute_exc = execute_exc

    @property
    @override
    def name(self) -> str:
        return "t"

    @property
    @override
    def short_description(self) -> str:
        return "t"

    @property
    @override
    def description(self) -> str:
        return "t"

    @property
    @override
    def path(self) -> str:
        return "/tools/internal/t"

    @property
    @override
    def parameters(self) -> list[ToolParameter]:
        return []

    @override
    def validate(self, kwargs: dict[str, Any]) -> None:
        if self._validate_exc is not None:
            raise self._validate_exc

    @override
    async def execute(self, **kwargs: Any) -> ToolOutput:
        if self._execute_exc is not None:
            raise self._execute_exc
        return ToolOutput(success=True, data="ok")


async def _call(tool: Tool) -> ToolResult:
    registry = ToolRegistry()
    registry.register_tool(tool)
    return await ToolExecutor(registry).call_tool(ToolCall(id="c1", name="t", arguments={}))


class TestExecutorPublicReason:
    """The executor gives a public reason only for ``validate``'s ToolValidationError, masked and without the tool path."""

    async def test_a_validate_that_crashes_with_driver_text_has_no_public_reason(self) -> None:
        """A non-validation exception raised from ``validate`` keeps its text off the person's stream."""
        result = await _call(_Tool(validate_exc=RuntimeError(DETAIL)))
        assert (result.is_error, result.public_reason) == (True, None)

    async def test_a_validation_error_raised_from_execute_has_no_public_reason(self) -> None:
        """Only ``validate``'s ToolValidationError is public; the same class raised mid-run is a plain failure."""
        result = await _call(_Tool(execute_exc=ToolValidationError(DETAIL)))
        assert (result.is_error, result.public_reason) == (True, None)

    async def test_a_validation_message_is_masked_and_loses_the_internal_path(self) -> None:
        """The public validation words carry no tool path and no token echoed from the arguments."""
        result = await _call(_Tool(validate_exc=ToolValidationError(f"/tools/internal/t: argument 'k' got {GHP!r}")))
        assert result.public_reason is not None
        assert "/tools/internal" not in result.public_reason
        assert GHP not in result.public_reason
        assert GHP not in str(result.content)


class TestCodeGraphMessagesThatOptIn:
    """The code-graph tools mark only fixed words plus the caller's input, never exception or store text."""

    async def test_an_invalid_regex_stays_unmarked_because_it_is_built_from_the_exception(self) -> None:
        """``invalid regex: {re.error}`` is exception text: it must not carry the marker."""
        result = await search_code_impl(
            graph_provider=MagicMock(), blob_store=MagicMock(), connector_id="c", org_id="o", user_id="u",
            pattern="(abc", mode="regex", path="src/",
        )
        assert "invalid regex" in result["error"]
        assert PUBLIC_ERROR_KEY not in result

    async def test_validation_messages_are_marked_and_name_only_the_callers_input(self) -> None:
        """Spot-check: the marked messages are fixed words plus what the caller passed, never store text."""
        graph = MagicMock()
        bad_edge = await get_neighbour_impl(
            graph_provider=graph, connector_id="c", org_id="o", user_id="u", file_path="a.py", edge_types=["CALL"],
        )
        empty = await search_code_impl(
            graph_provider=graph, blob_store=None, connector_id="c", org_id="o", user_id="u", pattern="  ",
        )
        for result in (bad_edge, empty):
            assert result.get(PUBLIC_ERROR_KEY) is True
        assert "CALL" in bad_edge["error"]
        assert not graph.mock_calls, "validation must not touch the graph"


class TestCodeGraphApiDropsTheMarker:
    """The code-graph HTTP API (and so the MCP tool that forwards it) never returns the internal marker."""

    async def test_the_api_answer_does_not_carry_the_internal_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The REST route (and so Node's MCP tool, which forwards the JSON) drops the marker."""
        from app.api.routes import code_graph as route

        container = MagicMock()
        monkeypatch.setattr(route, "_deps", AsyncMock(return_value=(container, MagicMock(), "o", "u")))
        monkeypatch.setattr(route, "_target", AsyncMock(return_value=SimpleNamespace(name="r", synced_commit=None)))
        monkeypatch.setattr(route, "_toolset", MagicMock())

        async def call(_toolset: object, _repo: object) -> tuple[bool, str]:
            return False, json.dumps(public_error("pattern is required"))

        response = await route._run(MagicMock(), SimpleNamespace(repo="r"), None, call)

        body = json.loads(response.body)
        assert body["error"] == "pattern is required"
        assert PUBLIC_ERROR_KEY not in body
