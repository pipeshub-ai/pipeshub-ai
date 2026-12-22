"""`MCPToolAdapter` (`app/agents/agent_loop/mcp_tool_adapter.py`) — identity/
parameters derived from `MCPToolInfo`, and `execute()` result normalization."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import mcp.types as mt
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, INVALID_PARAMS

from app.agent_loop_lib.core.context import CancellationToken
from app.agent_loop_lib.core.messages import ImagePart, ImageSource, TextPart
from app.agent_loop_lib.core.types import ToolCall, ToolResult
from app.agent_loop_lib.tools.errors import ToolValidationError
from app.agent_loop_lib.tools.executor import ToolExecutor
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.agent_loop.mcp_access import ResolvedMCPServer
from app.agents.agent_loop.mcp_tool_adapter import MCPToolAdapter
from app.agents.mcp.client import MCPConnectionError
from app.agents.mcp.errors import MCPHttpStatusError, MCPToolNotOfferedError
from app.agents.mcp.models import MCPToolInfo
from app.agents.mcp.oauth_client import MCPOAuthError
from app.agents.mcp.token_refresh import MCPTokenRefreshError
from app.utils import logging_fields
from app.utils.credential_refresh_log import MISCONFIGURED_REPEAT_S
from app.utils.log_redaction import WITHHELD
from app.utils.logger import log_record_fields
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.agents.mcp.refresh_failures import (
    BODY_SECRET,
    TOKEN_HOST,
    lock_contention_error,
    token_endpoint_error,
    token_request_error,
)


def _server() -> ResolvedMCPServer:
    return ResolvedMCPServer(
        instance_id="inst-1", name="JiraMCP", display_name="Jira MCP",
        instance={"authMode": "none"}, auth={}, owner_id="user-1", attached_tools=None,
    )


def _tool_info(**overrides: Any) -> MCPToolInfo:
    defaults: dict[str, Any] = {
        "name": "search", "namespaced_name": "mcp_jira_mcp_search",
        "description": "Search Jira issues",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "search text"}},
            "required": ["query"],
        },
    }
    defaults.update(overrides)
    return MCPToolInfo(**defaults)


def _call_result(
    *, is_error: bool = False, structured: dict[str, object] | None = None, texts: tuple[str, ...] = (),
) -> mt.CallToolResult:
    return mt.CallToolResult(
        content=[mt.TextContent(type="text", text=t) for t in texts],
        structuredContent=structured,
        isError=is_error,
    )


class _FakeSessionManager:
    def __init__(self, result: Any = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls: list[tuple[Any, str, dict]] = []
        self.progress_handlers: list[Any] = []

    async def call(self, server: ResolvedMCPServer, tool_name: str, arguments: dict, *, on_progress: Any = None) -> Any:  # noqa: ANN401
        self.calls.append((server, tool_name, arguments))
        self.progress_handlers.append(on_progress)
        if self._exc is not None:
            raise self._exc
        return self._result


def _make_adapter(session_manager: _FakeSessionManager) -> MCPToolAdapter:
    return MCPToolAdapter(_server(), _tool_info(), session_manager)


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def write(self, event: dict[str, Any]) -> bool:
        self.events.append(event)
        return True


class TestAMissingPermissionOffersTheSignInCard:
    REFUSED = "The Jira MCP server needs more permission for this (scopes: write). Ask the user to reconnect it."

    async def test_the_model_hears_of_the_button_and_the_card_lists_the_server(self) -> None:
        from app.agents.agent_loop.mcp_sign_in import BUTTON_HINT
        from app.agents.mcp.errors import MCPInsufficientScopeError

        context = make_context(client_name="pipeshub-ai", conversation_id="conv-1", protocol="agui")
        manager = _FakeSessionManager(exc=MCPInsufficientScopeError(self.REFUSED, scopes=["write"]))
        adapter = MCPToolAdapter(_server(), _tool_info(), manager, context=context)

        out = await adapter.execute(query="x")

        assert out.success is False
        assert out.error == f"{self.REFUSED} {BUTTON_HINT}"
        assert context.mcp_sign_in_needed == [
            {"instanceId": adapter.server.instance_id, "serverName": adapter.server.display_name, "scopes": ["write"]},
        ]

    async def test_where_no_card_shows_the_message_is_unchanged(self) -> None:
        from app.agents.mcp.errors import MCPInsufficientScopeError

        context = make_context()
        manager = _FakeSessionManager(exc=MCPInsufficientScopeError(self.REFUSED, scopes=["write"]))

        out = await MCPToolAdapter(_server(), _tool_info(), manager, context=context).execute(query="x")

        assert out.error == self.REFUSED
        assert context.mcp_sign_in_needed == []

    async def test_without_a_context_too(self) -> None:
        from app.agents.mcp.errors import MCPInsufficientScopeError

        out = await _make_adapter(_FakeSessionManager(exc=MCPInsufficientScopeError(self.REFUSED, scopes=["write"]))).execute(query="x")
        assert out.error == self.REFUSED


class TestTheServersProgressIsShown:
    @staticmethod
    def _adapter(sink: _Sink | None) -> tuple[MCPToolAdapter, _FakeSessionManager]:
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        context = make_context(event_sink=sink, protocol="agui", run_id="run-1")
        return MCPToolAdapter(_server(), _tool_info(), manager, context=context), manager

    async def test_reports_reach_the_activity_row_at_most_twice_a_second(self) -> None:
        sink = _Sink()
        adapter, manager = self._adapter(sink)
        await adapter.execute(query="x")
        (report,) = manager.progress_handlers

        with patch("app.agents.agent_loop.mcp_tool_adapter.time.monotonic", side_effect=[100.0, 100.2, 100.6]):
            await report(1.0, 4.0, "Reading\n  page 1")
            await report(2.0, 4.0, None)
            await report(3.0, 4.0, None)

        snapshots = [e["data"]["snapshot"] for e in sink.events]
        assert snapshots == [
            {"status": "running_tool", "current_tool": adapter.name, "progress": 1.0, "total": 4.0, "progress_message": "Reading page 1"},
            {"status": "running_tool", "current_tool": adapter.name, "progress": 3.0, "total": 4.0},
        ]
        assert all(e["event"] == "STATE_SNAPSHOT" and e["data"]["runId"] == "run-1" for e in sink.events)

    async def test_a_long_message_is_cut(self) -> None:
        sink = _Sink()
        adapter, manager = self._adapter(sink)
        await adapter.execute(query="x")

        await manager.progress_handlers[0](1.0, None, "x" * 1000)

        assert len(sink.events[0]["data"]["snapshot"]["progress_message"]) == 200
        assert "total" not in sink.events[0]["data"]["snapshot"]

    async def test_without_a_chat_to_show_it_nothing_listens(self) -> None:
        adapter, manager = self._adapter(None)
        await adapter.execute(query="x")
        assert manager.progress_handlers == [None]

    async def test_a_call_past_the_limit_says_so(self) -> None:
        from app.agents.mcp.client import MCPCallTooLongError

        adapter = _make_adapter(_FakeSessionManager(exc=MCPCallTooLongError("too long", limit_seconds=1800)))
        out = await adapter.execute(query="x")

        assert out.success is False
        assert "still working after 1800 seconds, the limit for one call" in out.error


class TestIdentity:
    def test_name_is_the_namespaced_tool_name(self) -> None:
        assert _make_adapter(_FakeSessionManager()).name == "mcp_jira_mcp_search"

    def test_path_includes_instance_id_and_raw_tool_name(self) -> None:
        assert _make_adapter(_FakeSessionManager()).path == "/mcp/inst-1/search"

    def test_short_description_falls_back_to_tool_name_without_description(self) -> None:
        adapter = MCPToolAdapter(_server(), _tool_info(description=None), _FakeSessionManager())
        assert adapter.short_description == "search"

    def test_description_falls_back_to_display_name_and_tool_name(self) -> None:
        adapter = MCPToolAdapter(_server(), _tool_info(description=None), _FakeSessionManager())
        assert adapter.description == "Jira MCP: search"

    def test_parameters_extracted_from_input_schema(self) -> None:
        params = _make_adapter(_FakeSessionManager()).parameters
        assert any(p.name == "query" and p.required for p in params)

    def test_raw_input_schema_returns_the_mcp_schema_verbatim(self) -> None:
        adapter = _make_adapter(_FakeSessionManager())
        assert adapter.raw_input_schema == {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "search text"}},
            "required": ["query"],
        }

    def test_raw_input_schema_is_a_well_formed_object_when_tool_has_no_schema(self) -> None:
        """`MCPToolInfo.input_schema` defaults to `{}` (never `None`) and
        `discovery.py` writes `input_schema or {}`, so a server that omits
        `inputSchema` for a zero-argument tool lands here. It must NOT stay
        `{}`: `AnthropicTransport._format_tools` forwards `input_schema`
        verbatim and the API rejects an empty schema, which fails every tool
        in the request rather than just this one."""
        adapter = MCPToolAdapter(_server(), _tool_info(input_schema={}), _FakeSessionManager())
        assert adapter.raw_input_schema == {"type": "object", "properties": {}}


class TestValidate:
    """Real validation against the MCP server's own schema (`raw_input_schema`
    via `parameters`), replacing the old `_PermissiveValidationMixin` no-op —
    see `MCPToolAdapter.validate`'s docstring for why it's still shallower
    than `Tool.validate()`'s default (unknown keys are allowed)."""

    def test_missing_required_argument_raises(self) -> None:
        adapter = _make_adapter(_FakeSessionManager())
        with pytest.raises(ToolValidationError, match="missing required argument 'query'"):
            adapter.validate({})

    def test_out_of_enum_value_raises_naming_allowed_values(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"status": {"type": "string", "enum": ["open", "closed"]}},
                "required": ["status"],
            }),
            _FakeSessionManager(),
        )
        with pytest.raises(ToolValidationError, match=r"must be one of .*open.*closed"):
            adapter.validate({"status": "archived"})

    def test_stringified_integer_is_coerced_not_rejected(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        kwargs = {"limit": "5"}
        adapter.validate(kwargs)
        assert kwargs["limit"] == 5

    def test_boolean_does_not_leak_into_a_numeric_field(self) -> None:
        """`isinstance(True, int)` is `True` in Python, so a naive numeric
        check would silently accept a boolean where an integer/float was
        expected — must be rejected instead."""
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        with pytest.raises(ToolValidationError, match="expected type 'integer'"):
            adapter.validate({"limit": True})

    def test_integral_float_is_coerced_for_an_integer_parameter(self) -> None:
        """JSON has one number type, so a model emitting `5.0` for an integer
        parameter means 5 — `isinstance(5.0, int)` being False is a Python
        detail, not a schema violation."""
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        kwargs = {"limit": 5.0}
        adapter.validate(kwargs)
        assert kwargs["limit"] == 5
        assert isinstance(kwargs["limit"], int)

    def test_fractional_float_is_still_rejected_for_an_integer_parameter(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        with pytest.raises(ToolValidationError, match="expected type 'integer'"):
            adapter.validate({"limit": 2.5})

    def test_unknown_extra_keys_are_allowed(self) -> None:
        """Deliberately more permissive than `Tool.validate()`'s default: an
        MCP `additionalProperties` schema can legitimately allow keys
        `parameters` doesn't know about, and a false local rejection would
        block a call that would have succeeded server-side."""
        adapter = _make_adapter(_FakeSessionManager())
        adapter.validate({"query": "x", "unexpected": 1})  # must not raise

    def test_none_value_for_optional_argument_is_allowed(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query"],
            }),
            _FakeSessionManager(),
        )
        kwargs = {"query": "x", "limit": None}
        adapter.validate(kwargs)  # must not raise
        assert kwargs == {"query": "x"}


def _adapter_with(properties: dict[str, Any], required: list[str], manager: _FakeSessionManager | None = None) -> MCPToolAdapter:
    return MCPToolAdapter(
        _server(),
        _tool_info(input_schema={"type": "object", "properties": properties, "required": required}),
        manager or _FakeSessionManager(),
    )


class TestUnsetOptionalArgumentsAreLeftOut:
    """Models write `null` (or the string `"null"`) for optional arguments they
    mean to leave unset. In JSON Schema an absent key and a null differ, so a
    server that checks its own schema (Metabase's `browse_data`) refused the
    whole call — `"limit": should be an integer` — and after three refusals
    `ToolErrorTracker` blocked the tool for the rest of the conversation."""

    BROWSE_DATA = {
        "query": {"type": "string"},
        "limit": {"type": "integer"},
        "database_id": {"type": "integer"},
        "table_ids": {"type": "array", "items": {"type": "integer"}},
        "fields": {"type": "object"},
        "response_format": {"type": "string", "enum": ["concise", "detailed"]},
    }

    async def test_the_server_never_sees_the_nulls(self) -> None:
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        adapter = _adapter_with(self.BROWSE_DATA, ["query"], manager)
        registry = ToolRegistry()
        registry.register_tool(adapter)
        arguments = {
            "query": "orders", "limit": None, "database_id": None, "table_ids": None,
            "fields": None, "response_format": "null",
        }

        result = await ToolExecutor(registry).call_tool(ToolCall(id="c1", name=adapter.name, arguments=arguments))

        assert result.is_error is False
        assert manager.calls[0][2] == {"query": "orders"}

    def test_an_omitted_argument_stays_omitted(self) -> None:
        kwargs = {"query": "orders"}
        _adapter_with(self.BROWSE_DATA, ["query"]).validate(kwargs)
        assert kwargs == {"query": "orders"}

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": ["string", "null"]},
            {"type": "string", "nullable": True},
            {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            {"oneOf": [{"type": "string"}, {"type": "null"}]},
            {"enum": ["alice", None]},
            {"description": "anything"},
            # OpenAPI 3.0's way to write a nullable reference.
            {"nullable": True, "allOf": [{"type": "object"}]},
        ],
    )
    def test_a_schema_that_accepts_null_still_gets_it(self, schema: dict[str, Any]) -> None:
        """Here null can mean "clear this field" (unassign), so leaving it out would turn
        the call into "change nothing"."""
        kwargs = {"assignee": None}
        _adapter_with({"assignee": schema}, []).validate(kwargs)
        assert kwargs == {"assignee": None}

    def test_a_union_without_a_null_arm_drops_it(self) -> None:
        kwargs = {"fields": None}
        _adapter_with({"fields": {"anyOf": [{"type": "string"}, {"type": "array"}]}}, []).validate(kwargs)
        assert kwargs == {}

    def test_an_all_of_that_refuses_null_drops_it(self) -> None:
        """No top-level `type`, but every `allOf` arm must hold, and this one refuses null."""
        kwargs = {"limit": None}
        _adapter_with({"limit": {"allOf": [{"type": "integer"}]}}, []).validate(kwargs)
        assert kwargs == {}

    def test_the_enclosing_type_refuses_null_even_when_the_arms_are_untyped(self) -> None:
        """JSON Schema applies the property's own type and its union together."""
        kwargs = {"owner": None}
        _adapter_with(
            {"owner": {"type": "object", "anyOf": [{"required": ["id"]}, {"required": ["name"]}]}}, [],
        ).validate(kwargs)
        assert kwargs == {}

    def test_the_string_null_for_an_enum_holding_null_is_left_out(self) -> None:
        """The fuzzy enum match used to call `.lower()` on the null member and crash."""
        kwargs = {"assignee": "null"}
        _adapter_with({"assignee": {"enum": ["alice", None]}}, []).validate(kwargs)
        assert kwargs == {}

    def test_a_wrong_value_for_a_numeric_enum_is_a_validation_error(self) -> None:
        with pytest.raises(ToolValidationError, match=r"must be one of \[1, 2\], got 'three'"):
            _adapter_with({"level": {"enum": [1, 2]}}, []).validate({"level": "three"})

    def test_null_for_a_required_argument_is_still_sent(self) -> None:
        """Leaving it out would only swap the server's answer for "missing"."""
        kwargs = {"query": None}
        _adapter_with(self.BROWSE_DATA, ["query"]).validate(kwargs)
        assert kwargs == {"query": None}

    @pytest.mark.parametrize("text", ["null", " NULL "])
    def test_the_string_null_for_an_optional_enum_is_left_out(self, text: str) -> None:
        kwargs = {"query": "orders", "response_format": text}
        _adapter_with(self.BROWSE_DATA, ["query"]).validate(kwargs)
        assert kwargs == {"query": "orders"}

    def test_the_string_null_for_an_optional_integer_is_left_out(self) -> None:
        kwargs = {"query": "orders", "limit": "null"}
        _adapter_with(self.BROWSE_DATA, ["query"]).validate(kwargs)
        assert kwargs == {"query": "orders"}

    def test_the_string_null_is_kept_where_the_schema_takes_a_string(self) -> None:
        kwargs = {"query": "null"}
        _adapter_with(self.BROWSE_DATA, []).validate(kwargs)
        assert kwargs == {"query": "null"}

    def test_the_string_null_for_a_required_enum_still_fails(self) -> None:
        with pytest.raises(ToolValidationError, match=r"must be one of \['concise', 'detailed'\], got 'null'"):
            _adapter_with(self.BROWSE_DATA, ["response_format"]).validate({"response_format": "null"})

    def test_any_other_wrong_value_for_an_optional_enum_still_fails(self) -> None:
        with pytest.raises(ToolValidationError, match="must be one of"):
            _adapter_with(self.BROWSE_DATA, []).validate({"response_format": "short"})


class TestValidateSkipsNonAuthoritativeTypes:
    """`parameters` is a lossy view of the schema: `_tool_parameter_from_json_schema`
    reports STRING for a property with no declared `type`, and `_unwrap_any_of`
    collapses a union to its first non-null arm. Type-checking against that
    view rejects calls the real schema permits, and since `ToolExecutor`'s
    `_usage_hint` is built from the same `parameters`, the correction handed
    back repeats the wrong type — the model can't recover, and three such
    turns let `ToolErrorTracker` block the tool for the rest of the request.
    So the type check only runs where the schema declares exactly one
    concrete type."""

    def test_untyped_property_accepts_a_non_string_value(self) -> None:
        """A property with no `type` accepts any JSON value. `parameters`
        reports it as STRING, so an object here used to be a hard reject."""
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"payload": {"description": "anything"}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        adapter.validate({"payload": {"nested": True}})  # must not raise

    def test_multi_arm_union_accepts_either_arm(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {
                    "fields": {"anyOf": [{"type": "string"}, {"type": "array"}]},
                },
                "required": [],
            }),
            _FakeSessionManager(),
        )
        adapter.validate({"fields": ["summary", "status"]})  # must not raise
        adapter.validate({"fields": "summary"})  # must not raise

    def test_one_of_union_accepts_either_arm(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"mode": {"oneOf": [{"type": "string"}, {"type": "integer"}]}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        adapter.validate({"mode": 3})  # must not raise

    def test_nullable_single_type_is_still_enforced(self) -> None:
        """`["string", "null"]` normalizes to a nullable string
        (`_normalized_schema_keywords`), which IS one concrete type — so the
        check still applies, and an explicit null is still accepted."""
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"assignee": {"type": ["string", "null"]}},
                "required": [],
            }),
            _FakeSessionManager(),
        )
        adapter.validate({"assignee": None})  # must not raise
        with pytest.raises(ToolValidationError, match="expected type 'string'"):
            adapter.validate({"assignee": {"id": 1}})

    def test_a_union_is_not_held_to_its_first_arms_enum(self) -> None:
        """`parameters` copies the enum of the first arm only; the integer arm takes any
        integer, and the server decides about a string."""
        adapter = _adapter_with(
            {"order": {"anyOf": [{"type": "string", "enum": ["asc", "desc"]}, {"type": "integer"}]}}, [],
        )
        for value in (5, "null"):
            kwargs = {"order": value}
            adapter.validate(kwargs)
            assert kwargs == {"order": value}

    def test_a_unions_own_enum_is_enforced(self) -> None:
        """An enum beside the union applies to every arm, so it is checked, and "null" outside
        it is left out like any other optional "null"."""
        adapter = _adapter_with(
            {"mode": {"anyOf": [{"type": "string"}, {"type": "integer"}], "enum": ["allowed"]}}, [],
        )
        with pytest.raises(ToolValidationError, match=r"must be one of \['allowed'\], got 7"):
            adapter.validate({"mode": 7})
        kwargs = {"mode": "null"}
        adapter.validate(kwargs)
        assert kwargs == {}

    def test_a_nullable_enum_is_still_enforced(self) -> None:
        """One non-null arm is the whole contract, so its enum still applies."""
        adapter = _adapter_with({"status": {"anyOf": [{"type": "string", "enum": ["open", "closed"]}, {"type": "null"}]}}, [])
        kwargs = {"status": "Open"}
        adapter.validate(kwargs)
        assert kwargs == {"status": "open"}
        with pytest.raises(ToolValidationError, match="must be one of"):
            adapter.validate({"status": "archived"})

    def test_enum_is_enforced_even_on_an_untyped_property(self) -> None:
        """Skipping the TYPE check must not skip the enum check — an `enum`
        is authoritative regardless of whether `type` is declared."""
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"status": {"enum": ["open", "closed"]}},
                "required": ["status"],
            }),
            _FakeSessionManager(),
        )
        with pytest.raises(ToolValidationError, match=r"must be one of .*open.*closed"):
            adapter.validate({"status": "archived"})

    def test_required_is_enforced_even_on_an_untyped_property(self) -> None:
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"payload": {"description": "anything"}},
                "required": ["payload"],
            }),
            _FakeSessionManager(),
        )
        with pytest.raises(ToolValidationError, match="missing required argument 'payload'"):
            adapter.validate({})


class TestValidationBlocksExecutionViaToolExecutor:
    """The point of real validation: a bad call must fail locally, in one
    turn, WITHOUT a network round trip to the MCP server — proven end to
    end through `ToolExecutor.call_tool`, the only path production code
    uses to reach `Tool.execute()`."""

    async def test_missing_required_argument_never_reaches_session_manager(self) -> None:
        session_manager = _FakeSessionManager()
        adapter = _make_adapter(session_manager)
        registry = ToolRegistry()
        registry.register_tool(adapter)
        executor = ToolExecutor(registry)

        result = await executor.call_tool(ToolCall(id="c1", name=adapter.name, arguments={}))

        assert result.is_error is True
        assert "missing required argument 'query'" in result.content
        assert session_manager.calls == []

    async def test_out_of_enum_value_never_reaches_session_manager(self) -> None:
        session_manager = _FakeSessionManager()
        adapter = MCPToolAdapter(
            _server(),
            _tool_info(input_schema={
                "type": "object",
                "properties": {"status": {"type": "string", "enum": ["open", "closed"]}},
                "required": ["status"],
            }),
            session_manager,
        )
        registry = ToolRegistry()
        registry.register_tool(adapter)
        executor = ToolExecutor(registry)

        result = await executor.call_tool(
            ToolCall(id="c1", name=adapter.name, arguments={"status": "archived"})
        )

        assert result.is_error is True
        assert "must be one of" in result.content
        # The card shows the first line: it names the argument, not the tool's internal path.
        assert result.content.startswith("argument 'status' must be one of")
        assert "/mcp/" not in result.content
        assert session_manager.calls == []


class TestExecuteSuccess:
    async def test_returns_structured_content_verbatim(self) -> None:
        result = _call_result(structured={"issues": ["PA-1"], "_links": {"self": "x"}})
        adapter = _make_adapter(_FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.success is True
        assert output.data == {"issues": ["PA-1"], "_links": {"self": "x"}}

    async def test_falls_back_to_content_text_blocks_without_structured_content(self) -> None:
        result = _call_result(texts=("hello", "world"))
        adapter = _make_adapter(_FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.success is True
        assert output.data == "hello\nworld"

    async def test_passes_kwargs_through_to_session_manager(self) -> None:
        session_manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        adapter = _make_adapter(session_manager)

        await adapter.execute(query="PA")

        assert session_manager.calls == [(_server(), "search", {"query": "PA"})]

    async def test_image_results_use_the_adapter_context(self) -> None:
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
        result = mt.CallToolResult(content=[mt.ImageContent(type="image", data=png, mimeType="image/png")])
        context = SimpleNamespace(is_multimodal_llm=True, tool_state={})
        adapter = MCPToolAdapter(_server(), _tool_info(), _FakeSessionManager(result=result), context=context)

        output = await adapter.execute(query="PA")

        assert [type(part) for part in output.data] == [ImagePart]


class TestAFailedCallIsLoggedSafely:
    """SEC-11: a failed call is one `tool_call.end` from the executor, by class, with no stack for an
    expected failure and never the error's text (a URL with an API key, the arguments); a bug keeps its stack."""

    async def _end_record(self, exc: Exception, caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
        adapter = _make_adapter(_FakeSessionManager(exc=exc))
        registry = ToolRegistry()
        registry.register_tool(adapter)
        with caplog.at_level(logging.DEBUG):
            await ToolExecutor(registry).call_tool(ToolCall(id="t1", name=adapter.name, arguments={"query": "PA"}))
        (record,) = [r for r in caplog.records if r.getMessage() == "tool_call.end"]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r is not record]
        return record

    async def test_an_http_error_logs_no_stack_and_no_api_key(self, caplog: pytest.LogCaptureFixture) -> None:
        request = httpx.Request("POST", "https://mcp.example.com/mcp?api_key=secret")
        error = httpx.HTTPStatusError(
            "Server error for url 'https://mcp.example.com/mcp?api_key=secret'",
            request=request, response=httpx.Response(500, request=request),
        )

        record = await self._end_record(error, caplog)

        assert record.levelno == logging.WARNING and not record.exc_text
        assert "secret" not in caplog.text
        fields = log_record_fields(record)
        assert isinstance(fields.pop("duration_ms"), int)
        assert fields == {
            "tool": "mcp_jira_mcp_search", "tool_call_id": "t1", "mcp_server_id": "inst-1",
            "outcome": "failure", "reason": "tool_error", "kind": "mcp",
            "error_class": "upstream_5xx", "mcp_reason": "unreachable", "error_type": "HTTPStatusError",
            "error_code": "unavailable",
        }

    async def test_a_401_says_so(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(MCPHttpStatusError(401, "The MCP server answered HTTP 401"), caplog)

        fields = log_record_fields(record)
        assert record.levelno == logging.WARNING and not record.exc_text
        assert (fields["error_class"], fields["mcp_reason"], fields["status"]) == ("auth_expired", "unauthorized", 401)

    async def test_a_timeout_logs_no_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(asyncio.TimeoutError(), caplog)

        assert record.levelno == logging.WARNING and not record.exc_text
        assert log_record_fields(record)["error_class"] == "timeout"

    async def test_an_expired_sign_in_logs_no_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(MCPTokenRefreshError("no refresh token"), caplog)

        assert record.levelno == logging.WARNING and not record.exc_text
        assert log_record_fields(record)["error_class"] == "auth_expired"

    async def test_a_rejected_oauth_client_is_our_misconfiguration(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(MCPOAuthError("rejected", error_code="invalid_client"), caplog)

        assert record.levelno == logging.ERROR
        assert log_record_fields(record)["error_class"] == "misconfigured"

    async def test_a_servers_refusal_is_a_warning_without_its_text(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(MCPError(INVALID_PARAMS, "bad sentinel-q", data={"echo": "sentinel-q"}), caplog)

        assert record.levelno == logging.WARNING and not record.exc_text
        assert log_record_fields(record)["error_class"] == "bad_request"
        assert "sentinel-q" not in caplog.text

    async def test_a_stale_tool_list_is_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(MCPToolNotOfferedError("gone"), caplog)

        assert record.levelno == logging.WARNING
        assert log_record_fields(record)["error_class"] == "not_found"

    async def test_a_refresh_the_provider_couldnt_answer_is_tagged_unreachable(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(await token_endpoint_error(503, {"error": "temporarily_unavailable"}), caplog)

        assert record.levelno == logging.WARNING and not record.exc_text
        fields = log_record_fields(record)
        assert (fields["error_class"], fields["mcp_reason"]) == ("unavailable", "unreachable")

    async def test_an_unexpected_error_keeps_its_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        record = await self._end_record(KeyError("structuredContent"), caplog)

        assert record.levelno == logging.ERROR and record.exc_text
        assert log_record_fields(record)["error_class"] == "internal"
        assert "error_message" not in log_record_fields(record)

    async def test_an_is_error_result_is_a_warning_without_its_text(self, caplog: pytest.LogCaptureFixture) -> None:
        adapter = _make_adapter(_FakeSessionManager(result=_call_result(is_error=True, texts=("sentinel-r",))))
        registry = ToolRegistry()
        registry.register_tool(adapter)
        with caplog.at_level(logging.DEBUG):
            result = await ToolExecutor(registry).call_tool(ToolCall(id="t2", name=adapter.name, arguments={"query": "q"}))

        (record,) = [r for r in caplog.records if r.getMessage() == "tool_call.end"]
        assert record.levelno == logging.WARNING
        assert log_record_fields(record)["reason"] == "server_error"
        assert "error_class" not in log_record_fields(record)
        assert "sentinel-r" not in caplog.text and result.content == "sentinel-r"

    async def test_the_adapter_says_what_kind_of_tool_it_is(self) -> None:
        adapter = _make_adapter(_FakeSessionManager())

        assert adapter.log_kind == "mcp"
        assert adapter.log_ids == {"mcp_server_id": "inst-1"}


class TestExecuteFailure:
    async def test_is_error_result_returns_failed_output(self) -> None:
        result = _call_result(is_error=True, texts=("tool exploded",))
        adapter = _make_adapter(_FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert output.error == "tool exploded"

    async def test_connection_error_returns_failed_output(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=MCPConnectionError("connection refused")))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert "connection refused" in output.error

    async def test_token_refresh_error_asks_to_reconnect(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=MCPTokenRefreshError("no refresh token at /services/mcp/credentials/x")))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert "Reconnect it in Workspace" in output.error
        assert "/services/mcp" not in output.error

    async def test_a_provider_outage_during_the_refresh_asks_to_try_again(self) -> None:
        outage = await token_endpoint_error(503, {"error": "temporarily_unavailable", "trace": BODY_SECRET})
        adapter = _make_adapter(_FakeSessionManager(exc=outage))

        output = await adapter.execute(query="PA")

        assert output.error == (
            "The sign-in to the Jira MCP MCP server couldn't be renewed: its sign-in provider is down or busy. "
            "Try again in a few minutes."
        )
        assert BODY_SECRET not in output.error and TOKEN_HOST not in output.error

    @pytest.mark.parametrize(("raised", "error_class"), [
        (httpx.ConnectError("All connection attempts failed"), "unavailable"),
        (httpx.ReadTimeout("timed out"), "timeout"),
    ], ids=["refused", "timed-out"])
    async def test_a_provider_that_never_answered_the_refresh_asks_to_try_again(
        self, raised: Exception, error_class: str,
    ) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=await token_request_error(raised)))

        output = await adapter.execute(query="PA")

        assert output.error == (
            "The sign-in to the Jira MCP MCP server couldn't be renewed: its sign-in provider is down or busy. "
            "Try again in a few minutes."
        )
        assert output.end_fields == {"error_class": error_class, "mcp_reason": "unreachable", "status": None, "level": None}

    async def test_another_processs_refresh_asks_to_try_again(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=await lock_contention_error()))

        output = await adapter.execute(query="PA")

        assert "Try again in a few minutes" in output.error
        assert "Reconnect" not in output.error
        assert "/services/mcp" not in output.error

    async def test_a_refused_refresh_still_asks_to_reconnect(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=await token_endpoint_error(400, {"error": "invalid_grant"})))

        output = await adapter.execute(query="PA")

        assert "Reconnect it in Workspace" in output.error

    async def test_oauth_error_never_shows_the_token_endpoint_body(self) -> None:
        adapter = _make_adapter(
            _FakeSessionManager(exc=MCPOAuthError('OAuth token request failed (400): {"error":"invalid_client","secret":"s3"}')),
        )

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert "invalid_client" not in output.error
        assert "Jira MCP" in output.error

    async def test_http_error_hides_the_request_url(self) -> None:
        request = httpx.Request("POST", "https://mcp.example.com/mcp?api_key=secret")
        error = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))
        adapter = _make_adapter(_FakeSessionManager(exc=error))

        output = await adapter.execute(query="PA")

        assert output.error == "The Jira MCP MCP server returned HTTP 500."

    async def test_http_error_inside_a_task_group_reads_as_its_status(self) -> None:
        request = httpx.Request("POST", "https://mcp.example.com/mcp")
        error = httpx.HTTPStatusError("busy", request=request, response=httpx.Response(503, request=request))
        adapter = _make_adapter(_FakeSessionManager(exc=ExceptionGroup("unhandled errors in a TaskGroup", [error])))

        output = await adapter.execute(query="PA")

        assert output.error == "The Jira MCP MCP server returned HTTP 503."

    async def test_http_401_says_the_credentials_were_rejected(self) -> None:
        request = httpx.Request("POST", "https://mcp.example.com/mcp")
        error = httpx.HTTPStatusError("no", request=request, response=httpx.Response(401, request=request))
        adapter = _make_adapter(_FakeSessionManager(exc=error))

        output = await adapter.execute(query="PA")

        assert "rejected the stored credentials" in output.error

    async def test_timeout_has_a_readable_message(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=asyncio.TimeoutError()))

        output = await adapter.execute(query="PA")

        assert "did not respond within 60 seconds" in output.error

    async def test_unexpected_error_text_has_urls_redacted(self) -> None:
        adapter = _make_adapter(
            _FakeSessionManager(exc=RuntimeError("fetch https://user:pw@api.example.com/v1?token=abc failed\ntrace")),
        )

        output = await adapter.execute(query="PA")

        assert output.error.startswith("The MCP tool call failed (RuntimeError): fetch https://api.example.com/v1")
        assert "token=abc" not in output.error
        assert "user:pw" not in output.error
        assert "trace" not in output.error

    async def test_unexpected_exception_returns_failed_output(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=ValueError("totally unexpected")))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert "totally unexpected" in output.error


# How a TypeScript-SDK server refuses arguments: the field it wants is on a later line.
_INVALID_PARAMS = (
    "MCP error -32602: Invalid arguments for tool create_page: [\n"
    '  {\n    "code": "invalid_type",\n    "expected": "string",\n    "received": "undefined",\n'
    '    "path": ["title"],\n    "message": "Required"\n  }\n]'
)


class TestTheServersOwnErrorReachesTheModelWhole:
    """So the model can correct its arguments: a first line alone ("Invalid arguments ...: [")
    names no field, and three such failures block the tool for the rest of the request."""

    async def test_an_invalid_arguments_error_names_the_field(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=MCPError(INVALID_PARAMS, _INVALID_PARAMS)))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert output.error == f"The {_server().display_name} MCP server returned an error: {_INVALID_PARAMS}"

    async def test_a_url_in_it_is_still_reduced(self) -> None:
        message = "Upstream refused: GET https://user:pw@api.example.com/v1?token=abc returned 400\nfix the query"
        adapter = _make_adapter(_FakeSessionManager(exc=MCPError(INVALID_PARAMS, message)))

        output = await adapter.execute(query="PA")

        assert "token=abc" not in output.error and "user:pw" not in output.error
        assert "fix the query" in output.error

    async def test_a_very_long_one_is_capped(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=MCPError(INVALID_PARAMS, "x" * 50_000)))

        output = await adapter.execute(query="PA")

        assert len(output.error) < 4_200

    async def test_the_sdks_own_stand_in_is_not_taken_for_the_servers_message(self) -> None:
        adapter = _make_adapter(_FakeSessionManager(exc=MCPError(CONNECTION_CLOSED, "Connection closed")))

        output = await adapter.execute(query="PA")

        assert "returned an error" not in output.error


_RAW_KEY = "q7Rz2mXv9LpT4wKsN3bY"


def _server_sent(auth_mode: str, auth: dict[str, Any]) -> ResolvedMCPServer:
    return replace(_server(), instance={"authMode": auth_mode}, auth=auth)


class TestACredentialTheServerEchoesIsMasked:
    """A server's error text reaches the model, the tool card, the stream and the saved chat.
    The text stays whole; only the credential in it is masked."""

    @pytest.mark.parametrize("echo", ["Bearer abcDEF123ghiJKL456", "Basic dXNlcjpwYXNzd29yZDEyMw=="])
    async def test_an_is_error_result_masks_a_scheme_credential(self, echo: str) -> None:
        result = _call_result(is_error=True, texts=(f"token '{echo}' was rejected; check the project key",))
        adapter = _make_adapter(_FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.success is False
        assert echo.split()[1] not in output.error
        assert "[REDACTED]" in output.error and "check the project key" in output.error

    async def test_an_is_error_result_masks_the_raw_api_token_it_was_sent(self) -> None:
        server = _server_sent("api_token", {"credentials": {"apiToken": _RAW_KEY}})
        result = _call_result(is_error=True, texts=(f"key {_RAW_KEY} has no access to project PA",))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == "key [REDACTED] has no access to project PA"

    @pytest.mark.parametrize("echo", ["q7Rz2mXv9L%3FpT4w+KsN3bY", "q7Rz2mXv9L%3fpT4w%20KsN3bY"])
    async def test_a_header_value_echoed_url_or_form_encoded_is_masked(self, echo: str) -> None:
        server = _server_sent("headers", {"credentials": {"headerName": "X-Api", "headerValue": "q7Rz2mXv9L?pT4w KsN3bY"}})
        result = _call_result(is_error=True, texts=(f"rejected {echo} for project PA",))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == "rejected [REDACTED] for project PA"

    async def test_a_sent_value_over_two_lines_is_masked_before_the_first_line_is_kept(self) -> None:
        value = "q7Rz2mXv9L\npT4wKsN3bY"
        server = _server_sent("api_token", {"credentials": {"env": {"ACME_KEY": value}}})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=RuntimeError(f"bad key {value} given")))

        output = await adapter.execute(query="PA")

        assert "q7Rz2m" not in output.error and "bad key [REDACTED] given" in output.error

    async def test_the_key_part_of_a_header_value_is_masked(self) -> None:
        server = _server_sent("headers", {"credentials": {"headerName": "X-Api", "headerValue": f"Token {_RAW_KEY}"}})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=MCPError(INVALID_PARAMS, f"bad key {_RAW_KEY}")))

        output = await adapter.execute(query="PA")

        assert _RAW_KEY not in output.error and "bad key [REDACTED]" in output.error

    async def test_a_json_rpc_error_masks_the_token_and_keeps_the_rest_whole(self) -> None:
        message = f"Bearer abcDEF123ghiJKL456 was rejected\n{_INVALID_PARAMS}"
        adapter = _make_adapter(_FakeSessionManager(exc=MCPError(INVALID_PARAMS, message)))

        output = await adapter.execute(query="PA")

        assert output.error == (
            f"The {_server().display_name} MCP server returned an error: Bearer [REDACTED] was rejected\n{_INVALID_PARAMS}"
        )

    async def test_a_json_rpc_error_masks_the_oauth_token_it_was_sent(self) -> None:
        server = _server_sent("oauth", {"oauthTokens": {"accessToken": _RAW_KEY}})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=MCPError(INVALID_PARAMS, f"{_RAW_KEY} expired")))

        output = await adapter.execute(query="PA")

        assert _RAW_KEY not in output.error

    async def test_a_progress_message_masks_the_token(self) -> None:
        sink = _Sink()
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        context = make_context(event_sink=sink, protocol="agui", run_id="run-1")
        adapter = MCPToolAdapter(_server_sent("api_token", {"credentials": {"apiToken": _RAW_KEY}}), _tool_info(), manager, context=context)
        await adapter.execute(query="x")

        await manager.progress_handlers[0](1.0, None, f"retrying with {_RAW_KEY}")

        assert sink.events[0]["data"]["snapshot"]["progress_message"] == "retrying with [REDACTED]"

    async def test_a_short_token_is_masked_inside_a_word_too(self) -> None:
        server = _server_sent("api_token", {"credentials": {"apiToken": "abc123"}})
        result = _call_result(is_error=True, texts=("abc123 rejected for project xabc123y",))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == "[REDACTED] rejected for project x[REDACTED]y"

    @pytest.mark.parametrize("auth", [
        {"credentials": {"apiToken": "k9z"}},  # saved before the API refused one this short
        {"credentials": {"env": {"ACME_KEY": "k9z"}}},
    ])
    async def test_a_value_under_four_characters_is_masked_only_where_it_stands_alone(self, auth: dict[str, Any]) -> None:
        result = _call_result(is_error=True, texts=("k9z rejected; check the project key",))
        adapter = MCPToolAdapter(_server_sent("api_token", auth), _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == "[REDACTED] rejected; check the project key"

    @pytest.mark.parametrize(("value", "text"), [
        ("1", "HTTP 401 from the server"),
        ("us", "invalid status for user"),
        ("key", "unknown keyboard layout"),
    ])
    async def test_a_short_plain_value_inside_words_keeps_the_text(self, value: str, text: str) -> None:
        server = _server_sent("api_token", {"credentials": {"env": {"ACME_FLAG": value}}})
        result = _call_result(is_error=True, texts=(text,))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == text

    async def test_a_text_with_a_short_value_inside_a_word_is_withheld(self) -> None:
        server = _server_sent("api_token", {"credentials": {"env": {"ACME_KEY": "k9z"}}})
        result = _call_result(is_error=True, texts=("k9z rejected; see ok9zz",))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == WITHHELD
        assert "k9z" not in output.error

    async def test_a_progress_message_masks_a_header_value_with_runs_of_spaces(self) -> None:
        sink = _Sink()
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        context = make_context(event_sink=sink, protocol="agui", run_id="run-1")
        server = _server_sent("headers", {"credentials": {"headerValue": "north  middle  south"}})
        adapter = MCPToolAdapter(server, _tool_info(), manager, context=context)
        await adapter.execute(query="x")

        await manager.progress_handlers[0](1.0, None, "sent north  middle  south")

        assert sink.events[0]["data"]["snapshot"]["progress_message"] == "sent [REDACTED]"

    async def test_a_structured_error_masks_a_short_env_value_after_a_newline(self) -> None:
        server = _server_sent("api_token", {"credentials": {"env": {"ACME_KEY": "k9z"}}})
        result = _call_result(is_error=True, structured={"message": "Rejected:\nk9z", "hint": "retry later"})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert json.loads(output.error) == {"message": "Rejected:\n[REDACTED]", "hint": "retry later"}

    async def test_a_text_error_written_as_json_masks_a_short_value_after_an_escape(self) -> None:
        server = _server_sent("api_token", {"credentials": {"env": {"ACME_KEY": "k9z"}}})
        result = _call_result(is_error=True, texts=('{"message": "Rejected:\\nk9z; retry later"}',))
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert output.error == '{"message": "Rejected:\\n[REDACTED]; retry later"}'

    async def test_a_structured_error_masks_a_token_its_json_escapes(self) -> None:
        token = 'q7Rz"2mXv9\\LpT4'
        server = _server_sent("api_token", {"credentials": {"apiToken": token}})
        result = _call_result(is_error=True, structured={"message": f"bad token {token}"})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(result=result))

        output = await adapter.execute(query="PA")

        assert "q7Rz" not in output.error
        assert "[REDACTED]" in output.error

    async def test_an_error_masks_a_token_a_refresh_replaced_during_the_call(self) -> None:
        server = _server_sent("oauth", {"oauthTokens": {"accessToken": "new-token-after-refresh"}})
        server.replaced_auth.append({"oauthTokens": {"accessToken": _RAW_KEY}})
        exc = MCPError(INVALID_PARAMS, f"token {_RAW_KEY} expired")
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=exc))

        output = await adapter.execute(query="PA")

        assert _RAW_KEY[:5] not in output.error

    async def test_a_json_rpc_error_masks_a_header_value_pattern_redaction_would_change(self) -> None:
        header = "q7Rz2mXv9LpT4wKsN3bY password=hidden"
        server = _server_sent("headers", {"credentials": {"headerValue": header}})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=MCPError(INVALID_PARAMS, f"bad header {header}")))

        output = await adapter.execute(query="PA")

        assert "q7Rz2m" not in output.error
        assert output.error.endswith("bad header [REDACTED]")

    async def test_a_token_cut_by_the_progress_cap_leaves_no_part_of_it(self) -> None:
        sink = _Sink()
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        context = make_context(event_sink=sink, protocol="agui", run_id="run-1")
        adapter = MCPToolAdapter(_server_sent("api_token", {"credentials": {"apiToken": _RAW_KEY}}), _tool_info(), manager, context=context)
        await adapter.execute(query="x")

        await manager.progress_handlers[0](1.0, None, f"{'x' * 190} {_RAW_KEY}")

        assert _RAW_KEY[:5] not in sink.events[0]["data"]["snapshot"]["progress_message"]

    async def test_a_token_cut_by_the_server_error_cap_leaves_no_part_of_it(self) -> None:
        server = _server_sent("api_token", {"credentials": {"apiToken": _RAW_KEY}})
        message = f"{'x' * 3_990} {_RAW_KEY}"
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=MCPError(INVALID_PARAMS, message)))

        output = await adapter.execute(query="PA")

        assert _RAW_KEY[:5] not in output.error

    async def test_a_tool_error_that_starts_with_a_longest_allowed_token_shows_none_of_it(self) -> None:
        big_key = "k" + "Q7z" * 5_461  # 16,384 characters, the longest token a sign-in accepts
        server = _server_sent("api_token", {"credentials": {"apiToken": big_key}})
        adapter = MCPToolAdapter(server, _tool_info(), _FakeSessionManager(exc=MCPError(INVALID_PARAMS, f"{big_key} rejected")))

        output = await adapter.execute(query="PA")

        assert big_key[:20] not in output.error
        assert output.error.endswith("[REDACTED] rejected")

    async def test_a_progress_message_of_a_longest_allowed_token_shows_none_of_it(self) -> None:
        big_key = "k" + "Q7z" * 5_461
        sink = _Sink()
        manager = _FakeSessionManager(result=_call_result(texts=("ok",)))
        context = make_context(event_sink=sink, protocol="agui", run_id="run-1")
        adapter = MCPToolAdapter(_server_sent("api_token", {"credentials": {"apiToken": big_key}}), _tool_info(), manager, context=context)
        await adapter.execute(query="x")

        await manager.progress_handlers[0](1.0, None, big_key)

        assert big_key[:20] not in sink.events[0]["data"]["snapshot"]["progress_message"]

    async def test_an_http_5xx_still_gives_only_its_status(self) -> None:
        request = httpx.Request("POST", "https://mcp.example.com/mcp")
        response = httpx.Response(502, request=request, text=f"token 'Bearer {_RAW_KEY}' was rejected")
        adapter = _make_adapter(_FakeSessionManager(exc=httpx.HTTPStatusError("bad gateway", request=request, response=response)))

        output = await adapter.execute(query="PA")

        assert output.error == "The Jira MCP MCP server returned HTTP 502."


def _tool_result(content: object, *, is_error: bool = False) -> ToolResult:
    return ToolResult(tool_call_id="c1", name="mcp_jira_mcp_search", content=content, is_error=is_error)


class TestDisplay:
    def test_display_name_names_the_server_and_the_raw_tool(self) -> None:
        adapter = _make_adapter(_FakeSessionManager())

        assert adapter.display_name == "Jira MCP · search"

    def test_display_name_takes_the_servers_title_for_the_tool(self) -> None:
        # TOOLNAMES: the MCP `title` annotation is the tool's human name; the UI humanizes a bare id itself.
        adapter = MCPToolAdapter(_server(), _tool_info(annotations={"title": "  Search issues "}), _FakeSessionManager())

        assert adapter.display_name == "Jira MCP · Search issues"

    def test_display_name_ignores_a_blank_or_non_text_title(self) -> None:
        for title in ("   ", 7, None):
            adapter = MCPToolAdapter(_server(), _tool_info(annotations={"title": title}), _FakeSessionManager())
            assert adapter.display_name == "Jira MCP · search"

    def test_summarize_args_lists_the_arguments(self) -> None:
        adapter = _make_adapter(_FakeSessionManager())

        assert adapter.summarize_args({"query": "PA", "limit": 5}) == 'query: "PA", limit: 5'

    def test_summarize_args_is_none_without_arguments(self) -> None:
        assert _make_adapter(_FakeSessionManager()).summarize_args({}) is None


class TestSummarizeResult:
    def _summary(self, content: object, *, is_error: bool = False) -> str | None:
        return _make_adapter(_FakeSessionManager()).summarize_result({}, _tool_result(content, is_error=is_error))

    def test_dict_with_a_list_counts_its_items(self) -> None:
        assert self._summary({"total": 2, "events": [{}, {}]}) == "Found 2 events"

    def test_single_item_is_singular(self) -> None:
        assert self._summary({"events": [{}]}) == "Found 1 event"

    def test_one_record_is_named(self) -> None:
        assert self._summary({"id": 1, "name": "x"}) == "x"
        assert self._summary({"id": 1, "size": 5}) == "Returned 2 fields"

    def test_list_counts_items(self) -> None:
        assert self._summary([1, 2, 3]) == "Found 3 results"

    def test_json_text_is_read_not_quoted(self) -> None:
        text = '{"issues": [{"key": "PA-1", "fields": {"summary": "Login fails"}}], "isLast": true}'
        assert self._summary(text) == "Found 1 issue"

    def test_text_uses_its_first_non_empty_line(self) -> None:
        assert self._summary("\n  First line\nsecond") == "First line"

    def test_empty_output(self) -> None:
        assert self._summary("") == "No output"

    def test_error_uses_the_first_line_only(self) -> None:
        assert self._summary("rate limited\ntrace...", is_error=True) == "Failed: rate limited"

    def test_image_parts_are_counted(self) -> None:
        content = [TextPart(text="Chart of Q3"), ImagePart(source=ImageSource(type="base64", data="AAAA"))]

        assert self._summary(content) == "Returned 1 image: Chart of Q3"


class TestResultView:
    def test_a_search_is_a_table_and_is_parsed_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.agents.agent_loop import mcp_tool_adapter

        calls: list[object] = []
        real = mcp_tool_adapter.describe
        monkeypatch.setattr(mcp_tool_adapter, "describe", lambda content: calls.append(content) or real(content))
        adapter = _make_adapter(_FakeSessionManager())
        result = _tool_result('{"issues": [{"key": "PA-1", "fields": {"summary": "Login fails", "status": {"name": "Done"}}}]}')

        assert adapter.summarize_result({}, result) == "Found 1 issue"
        view = adapter.result_view({}, result)
        assert view is not None and view["columns"] == ["Key", "Summary", "Status"]
        assert len(calls) == 1

    @pytest.mark.parametrize("content,is_error", [
        ("plain words", False),
        ('{"issues": []}', True),
        ([TextPart(text="a"), ImagePart(source=ImageSource(type="base64", data="AAAA"))], False),
    ])
    def test_no_view_for_text_errors_or_images(self, content: object, is_error: bool) -> None:
        adapter = _make_adapter(_FakeSessionManager())
        assert adapter.result_view({}, _tool_result(content, is_error=is_error)) is None


class _HangingSessionManager:
    """A server that never answers; records whether the call was abandoned."""

    def __init__(self) -> None:
        self.cancelled = False
        self.started = asyncio.Event()

    async def call(self, server: ResolvedMCPServer, tool_name: str, arguments: dict, **_kwargs: Any) -> Any:  # noqa: ANN401
        self.started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _context_with_token() -> tuple[Any, CancellationToken]:
    token = CancellationToken()
    return make_context(cancellation_token=token), token


class TestStopInterruptsACall:
    async def test_stop_ends_a_call_that_is_still_waiting(self) -> None:
        session_manager = _HangingSessionManager()
        context, token = _context_with_token()
        adapter = MCPToolAdapter(_server(), _tool_info(), session_manager, context=context)

        execution = asyncio.create_task(adapter.execute(query="x"))
        await session_manager.started.wait()
        token.cancel()
        output = await asyncio.wait_for(execution, timeout=2)

        assert output.success is False
        assert "Stopped before the Jira MCP MCP server answered" in output.error
        assert output.end_fields == {"reason": "stopped", "error_class": "cancelled"}
        assert session_manager.cancelled is True

    async def test_without_a_stop_the_result_comes_back(self) -> None:
        context, _ = _context_with_token()
        adapter = MCPToolAdapter(_server(), _tool_info(), _FakeSessionManager(result=_call_result(texts=("found 3",))), context=context)

        output = await adapter.execute(query="x")

        assert output.success is True

    async def test_a_failure_still_reads_as_a_failure(self) -> None:
        context, _ = _context_with_token()
        adapter = MCPToolAdapter(_server(), _tool_info(), _FakeSessionManager(exc=MCPConnectionError("Connection refused")), context=context)

        output = await adapter.execute(query="x")

        assert output.success is False
        assert "Connection refused" in output.error

    async def test_cancelling_the_turn_cancels_the_call(self) -> None:
        session_manager = _HangingSessionManager()
        context, _ = _context_with_token()
        adapter = MCPToolAdapter(_server(), _tool_info(), session_manager, context=context)

        execution = asyncio.create_task(adapter.execute(query="x"))
        await session_manager.started.wait()
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        await asyncio.sleep(0)

        assert session_manager.cancelled is True


class TestAMisconfiguredSignInIsAnErrorOnceAnHour:
    """A refresh that can't work until an admin acts (no OAuth client) fails every turn: its `tool_call.end` is ERROR
    once an hour per server, DEBUG in between, with the class the refresh's own `end` said."""

    @pytest.fixture(autouse=True)
    def _fresh_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(logging_fields, "_log_once_last", {})

    async def _turn(self, exc: Exception, caplog: pytest.LogCaptureFixture, server: str = "inst-1") -> logging.LogRecord:
        adapter = MCPToolAdapter(replace(_server(), instance_id=server), _tool_info(), _FakeSessionManager(exc=exc))
        registry = ToolRegistry()
        registry.register_tool(adapter)
        with caplog.at_level(logging.DEBUG):
            await ToolExecutor(registry).call_tool(ToolCall(id="t1", name=adapter.name, arguments={"query": "PA"}))
        return [r for r in caplog.records if r.getMessage() == "tool_call.end"][-1]

    async def test_the_second_turn_in_the_hour_is_debug_and_another_server_is_not(self, caplog: pytest.LogCaptureFixture) -> None:
        def no_client() -> Exception:
            return MCPTokenRefreshError("No OAuth client configuration found", refresh_reason="config_missing")

        first = await self._turn(no_client(), caplog)
        second = await self._turn(no_client(), caplog)
        other = await self._turn(no_client(), caplog, server="inst-2")
        for key in logging_fields._log_once_last:
            logging_fields._log_once_last[key] -= MISCONFIGURED_REPEAT_S + 1
        later = await self._turn(no_client(), caplog)

        assert [r.levelno for r in (first, second, other, later)] == [logging.ERROR, logging.DEBUG, logging.ERROR, logging.ERROR]
        assert {log_record_fields(r)["error_class"] for r in (first, second, other, later)} == {"misconfigured"}

    @pytest.mark.parametrize("refresh_reason", ["lock_contention", "host_unresolved"])
    async def test_an_unavailable_refresh_is_never_gated(self, caplog: pytest.LogCaptureFixture, refresh_reason: str) -> None:
        def failure() -> Exception:
            return MCPOAuthError("x", refresh_reason=refresh_reason)

        lines = [await self._turn(failure(), caplog), await self._turn(failure(), caplog)]

        assert [(r.levelno, log_record_fields(r)["error_class"]) for r in lines] == [(logging.WARNING, "unavailable")] * 2
