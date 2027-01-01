"""Per-tool approvals (`app/agents/agent_loop/tool_approvals.py`): the decision, the stores, the
PreToolUse gate, and answering a card, end to end through real agent runs: one request stops on
the card, and the answer resumes it in the same turn."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.context import RunContext
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.events.base import AgentEvent, EventType, ToolCallStatus
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
from app.agent_loop_lib.hooks.middleware.decisions import PreDecision
from app.agent_loop_lib.hooks.registry import HookRegistry
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.tools.builtin.planning.task_complete import TaskCompleteTool
from app.agent_loop_lib.tools.executor import ToolExecutor
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop import tool_approvals as approvals
from app.agents.agent_loop.factory import PipesHubAgentFactory, last_real_user_query
from app.agents.agent_loop.mcp_access import ResolvedMCPServer
from app.agents.agent_loop.mcp_tool_adapter import MCPToolAdapter
from app.agents.agent_loop.tool_approvals import (
    PendingCall,
    ToolApprovalAnswer,
    ToolRules,
    decide,
    shown_value,
)
from app.agents.mcp.models import MCPToolInfo
from app.utils.logger import log_record_fields
from tests.support.config_double import bridge_cas_class
from tests.support.mcp_tool_rule_layer import FakeLayer, install
from tests.unit.agents.adapter.conftest import make_context
from tests.unit.agents.adapter.support.scripted_transport import (
    ScriptedStep,
    ScriptedTransport,
)


class _Store:
    """`ConfigurationService` as the approvals use it."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}
        self.writes_fail = False
        self.reads_fail = False

    async def get_config(
        self, key: str, default: Any = None, use_cache: bool = False, *, raise_on_error: bool = False, keep_in_cache: bool = True,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        assert use_cache is False
        assert keep_in_cache is False or "/toolset-tool-rules/" not in key  # an instance's own record may be kept
        if self.reads_fail:
            # Like the real store: a failed read is the default unless the caller asks for the error.
            if raise_on_error:
                raise ConnectionError("the store is down")
            return default
        return copy.deepcopy(self.values.get(key, default))

    async def set_config(self, key: str, value: Any, *, ttl_seconds: int | None = None, keep_in_cache: bool = True) -> bool:  # noqa: ANN401
        assert keep_in_cache is False
        await asyncio.sleep(0)  # a real write yields; parallel calls interleave here
        if self.writes_fail:
            return False
        self.values[key] = copy.deepcopy(value)
        self.ttls[key] = ttl_seconds
        return True

    async def update_config(self, key: str, mutate: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        # Through set_config, so a test that makes the store fail sees the rule write fail too.
        return await self.set_config(key, mutate(copy.deepcopy(self.values.get(key))), **kwargs)

    async def create_config_if_absent(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:  # noqa: ANN401
        if key in self.values:
            return False
        self.values[key] = value
        self.ttls[key] = ttl_seconds
        return True

    def pending(self) -> list[dict[str, Any]]:
        return [v for k, v in self.values.items() if "/tool-approvals/pending/" in k]

bridge_cas_class(_Store)


_ASK, _ALLOW, _BLOCK = "ask", "allow", "block"


class TestDecide:
    @pytest.mark.parametrize("kind,expected", [("read", _ALLOW), ("write", _ASK), ("destructive", _BLOCK)])
    def test_the_starting_rule_follows_what_the_tool_does(self, kind: str, expected: str) -> None:
        assert decide(source="mcp", own=None, kind=kind, watched=True).rule == expected  # type: ignore[arg-type]

    def test_a_deleting_tool_is_denied_by_default_until_someone_allows_it(self) -> None:
        assert decide(source="mcp", own=None, kind="destructive", watched=True) == approvals.Verdict(_BLOCK, "default")
        assert decide(source="mcp", own=_ASK, kind="destructive", watched=True).rule == _ASK
        assert decide(source="mcp", own=_ALLOW, kind="destructive", watched=True).rule == _ALLOW

    @pytest.mark.parametrize("own", [_ALLOW, _ASK, _BLOCK])
    def test_the_own_rule_replaces_the_starting_one(self, own: str) -> None:
        assert decide(source="mcp", own=own, kind="read", watched=True).rule == own  # type: ignore[arg-type]

    def test_a_block_says_whose_it_is(self) -> None:
        assert decide(source="mcp", own=_BLOCK, kind="write", watched=True).reason == "own"
        assert decide(source="mcp", own=_BLOCK, kind="destructive", watched=True).reason == "own"
        assert decide(source="mcp", own=None, kind="destructive", watched=True).reason == "default"

    def test_the_approved_call_runs(self) -> None:
        """Answering the card is the asking."""
        assert decide(source="mcp", own=None, kind="write", watched=True, approved_call=True).rule == _ALLOW

    def test_the_approved_call_is_still_stopped_by_a_block(self) -> None:
        verdict = decide(source="mcp", own=_BLOCK, kind="write", watched=True, approved_call=True)
        assert verdict.rule == _BLOCK

    def test_nobody_watching_turns_ask_into_block(self) -> None:
        assert decide(source="mcp", own=None, kind="write", watched=False) == approvals.Verdict(_BLOCK, "unattended")
        # Only what the person pre-approved runs where nobody can answer.
        assert decide(source="mcp", own=_ALLOW, kind="write", watched=False).rule == _ALLOW
        assert decide(source="mcp", own=None, kind="read", watched=False).rule == _ALLOW
        assert decide(source="mcp", own=_BLOCK, kind="write", watched=False).rule == _BLOCK


class TestEnabledOnProject:
    """A project chat loads only the tools the project enables, so one that would start at Block
    asks instead; what someone set, and an unwatched run, are unchanged."""

    def test_a_deleting_tool_nobody_set_a_rule_for_asks(self) -> None:
        verdict = decide(source="mcp", own=None, kind="destructive", watched=True, enabled_on_project=True)
        assert verdict.rule == _ASK

    def test_a_block_someone_set_still_blocks(self) -> None:
        verdict = decide(source="mcp", own=_BLOCK, kind="destructive", watched=True, enabled_on_project=True)
        assert verdict == approvals.Verdict(_BLOCK, "own")

    def test_nobody_watching_still_blocks(self) -> None:
        verdict = decide(source="mcp", own=None, kind="destructive", watched=False, enabled_on_project=True)
        assert verdict == approvals.Verdict(_BLOCK, "unattended")

    def test_the_approved_call_runs(self) -> None:
        verdict = decide(
            source="mcp", own=None, kind="destructive", watched=True, approved_call=True, enabled_on_project=True,
        )
        assert verdict.rule == _ALLOW

    @pytest.mark.parametrize("kind,expected", [("read", _ALLOW), ("write", _ASK)])
    def test_other_kinds_keep_their_starting_rule(self, kind: str, expected: str) -> None:
        assert decide(source="mcp", own=None, kind=kind, watched=True, enabled_on_project=True).rule == expected  # type: ignore[arg-type]

    async def test_the_gate_shows_a_card_in_a_project_chat(self) -> None:
        store = _Store()
        ctx = await _gate(
            _context(store, project_tools_selected=True), _adapter(read_only=False, name="delete_issue"), key="X-1",
        )
        assert ctx.decision == PreDecision.ASK
        assert ctx.pending_approval is not None
        assert ctx.pending_approval.details["kind"] == "destructive"
        assert len(store.pending()) == 1

    async def test_the_gate_still_denies_outside_a_project(self) -> None:
        ctx = await _gate(_context(), _adapter(read_only=False, name="delete_issue"), key="X-1")
        assert ctx.decision == PreDecision.DENY


class TestToolsetStartingRules:
    """A toolset tool is one of PipesHub's own integrations: its writes run, a deleting call asks."""

    @pytest.mark.parametrize("watched", [True, False])
    def test_a_write_runs_watched_or_not(self, watched: bool) -> None:
        assert decide(source="toolset", own=None, kind="write", watched=watched).rule == _ALLOW

    @pytest.mark.parametrize("watched", [True, False])
    def test_a_read_runs(self, watched: bool) -> None:
        assert decide(source="toolset", own=None, kind="read", watched=watched).rule == _ALLOW

    def test_a_deleting_call_asks_where_someone_can_answer(self) -> None:
        assert decide(source="toolset", own=None, kind="destructive", watched=True).rule == _ASK

    def test_a_deleting_call_is_blocked_where_nobody_can_answer(self) -> None:
        verdict = decide(source="toolset", own=None, kind="destructive", watched=False)
        assert verdict == approvals.Verdict(_BLOCK, "unattended")

    def test_mcp_tools_keep_their_own_starting_rules(self) -> None:
        assert decide(source="mcp", own=None, kind="write", watched=True).rule == _ASK
        assert decide(source="mcp", own=None, kind="destructive", watched=True).rule == _BLOCK


class TestSqlStatements:
    """Free-form SQL tools: a statement that is one plain read keeps the tool's kind; anything else,
    writes included, asks first, as a call that can't be undone."""

    @pytest.mark.parametrize("sql", [
        "SELECT * FROM orders WHERE id = 1",
        "  select count(*) from t;  ",
        "SHOW TABLES",
        "DESCRIBE orders",
        "EXPLAIN SELECT * FROM t",
        "WITH recent AS (SELECT * FROM orders) SELECT * FROM recent",
        "SELECT '#1' AS tag",
        "SELECT 'drop table x; delete from y' AS note",
        "SELECT 1 -- delete everything later\n",
        "SELECT /* drop */ 1",
        "/* c */ SELECT audit_log_write('x')",
        "SELECT audit_log_write('x'), ';' AS s",
        "SELECT audit_log_write('x'), 'INTO' AS s",
    ])
    def test_plain_reads_keep_their_kind(self, sql: str) -> None:
        assert approvals.sql_keeps_its_kind(sql)

    @pytest.mark.parametrize("sql", [
        "INSERT INTO t (a) VALUES (1)",
        "UPDATE t SET a = 2 WHERE id = 1",
        # Not positively a plain read: a parenthesised select.
        "(SELECT audit_log_write('x'))",
        "SELECT * FROM customers FOR UPDATE",
        "WITH x AS (UPDATE customers SET email = NULL RETURNING *) SELECT * FROM x",
        "EXPLAIN ANALYZE DELETE FROM customers",
        "EXPLAIN ANALYSE SELECT 1",
        "EXPLAIN (ANALYSE) SELECT 1",
        "EXPLAIN (FORMAT JSON, ANALYSE) SELECT 1",
        # Names split from their "(" by a comment, escaped identifiers, functions that run a string.
        "SELECT pg_terminate_backend--x\n(1)",
        "SELECT SLEEP#x\n(1)",
        "SELECT U&\"pg_s\\006Ceep\"(1)",
        "SELECT query_to_xml('select pg_terminate_backend(1)', true, true, '')",
        "SELECT cursor_to_xml('c', 1, true, true, '')",
        "SELECT exec_sql('DROP TABLE t')",
        "DELETE FROM orders",
        "DROP TABLE orders",
        "TRUNCATE orders",
        # A function that acts on the server, other sessions, files, locks or the clock.
        "SELECT pg_terminate_backend(123)",
        "SELECT pg_cancel_backend(123)",
        "SELECT set_config('search_path', 'x', false)",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_ls_dir('/')",
        "SELECT lo_import('/etc/passwd')",
        "SELECT lo_export(1, '/tmp/x')",
        "SELECT setval('s', 1)",
        "SELECT nextval('s')",
        "SELECT pg_advisory_lock(1)",
        "SELECT pg_sleep(60)",
        "SELECT pg_sleep /* x */ (60)",
        "SELECT SLEEP(60)",
        "SELECT sleep\n(60)",
        "SELECT BENCHMARK(100000000, MD5('a'))",
        "SELECT LOAD_FILE('/etc/hostname')",
        "SELECT GET_LOCK('a', 60)",
        "SELECT dblink_exec('host=x', 'DROP TABLE t')",
        "SELECT @x := 1",
        "COPY orders TO '/tmp/x'",
        "ALTER TABLE orders DROP COLUMN note",
        "GRANT ALL ON orders TO bob",
        "REVOKE SELECT ON orders FROM bob",
        "REPLACE INTO t VALUES (1)",
        "CREATE TABLE t (a int)",
        "SELECT 1; DELETE FROM orders",
        "WITH gone AS (DELETE FROM t RETURNING *) SELECT * FROM gone",
        "",
        "   ;  ",
        None,
        # Read one way by MariaDB and another by Redshift, so where they end is unclear.
        "SELECT 'a\\'; DELETE FROM t; --'",
        "SELECT `x;DELETE FROM t`",
        "SELECT 1 /*! ; DROP TABLE t */",
        "SELECT 1 --x; DELETE FROM t",
        "SELECT 1 # ; DROP TABLE t",
        "# update cancelled orders\nDELETE FROM orders WHERE status='cancelled'",
        "# select the old rows\nDROP TABLE t",
        # SELECT ... INTO makes a table, or writes a file on the database server.
        "SELECT * INTO new_table FROM old",
        "SELECT * FROM t INTO OUTFILE '/tmp/t.csv'",
        "SELECT * FROM t INTO DUMPFILE '/tmp/t.bin'",
        "WITH c AS (SELECT 1 AS a) SELECT a FROM c INTO OUTFILE '/tmp/a.txt'",
        # Comments that MariaDB runs or ignores and Redshift ignores: fail closed on any left over.
        "/*!select*/ DELETE FROM orders",
        "/*!update*/ TRUNCATE orders",
        "/*!50701 select */ DELETE FROM orders",
        "/*!insert*/ SELECT * INTO new_table FROM old",
        "SELECT * INTO new_table FROM old /*M insert */",
        "SELECT *--insert\nINTO new_table FROM old",
        "SELECT 1 */ DELETE FROM t",
        # "insert" as an alias doesn't make INTO an INSERT, and a CTE's INSERT asks too.
        "SELECT 1 AS insert INTO new_table FROM (SELECT 1) s",
        "SELECT * INTO new_table FROM (SELECT 1) insert",
        "WITH c AS (SELECT 1 AS a) SELECT a AS insert INTO new_table FROM c",
        "WITH c AS (SELECT 1 AS a) INSERT INTO t SELECT a FROM c",
        # Redshift reads `#` as XOR, so the "comment" is code there.
        "SELECT 1 # 2 INTO new_table FROM old",
    ])
    def test_anything_else_needs_approval(self, sql: Any) -> None:  # noqa: ANN401
        assert not approvals.sql_keeps_its_kind(sql)

    def test_a_sql_tool_call_takes_the_kind_of_its_statement(self) -> None:
        target = SimpleNamespace(kind="write")
        path = "/tools/mariadb/execute_query"
        assert approvals.call_kind(target, path, {"query": "SELECT 1"}) == "write"
        assert approvals.call_kind(target, path, {"query": "UPDATE t SET a = 1"}) == "destructive"
        assert approvals.call_kind(target, path, {"query": "DELETE FROM t"}) == "destructive"
        assert approvals.call_kind(target, path, {}) == "destructive"
        # Other tools keep their own kind, whatever their arguments say.
        assert approvals.call_kind(target, "/tools/jira/create_issue", {"query": "DROP TABLE t"}) == "write"

    def test_one_of_several_instances_is_checked_by_the_path_its_tool_was_declared_with(self) -> None:
        target = SimpleNamespace(kind="write", tool=SimpleNamespace(declared_path="/tools/mariadb/execute_query"))
        path = "/tools/mariadb_a1b2/execute_query"
        assert approvals.call_kind(target, path, {"query": "SELECT 1"}) == "write"
        assert approvals.call_kind(target, path, {"query": "DELETE FROM t"}) == "destructive"


class TestDocsBatchUpdate:
    """A Docs batch update keeps its kind only when every request adds or restyles content."""

    @pytest.mark.parametrize("requests", [
        [{"insertText": {"location": {"index": 1}, "text": "Hi"}}],
        [{"replaceAllText": {"containsText": {"text": "a"}, "replaceText": "b"}}, {"updateTextStyle": {}}],
        [{"insertTable": {"rows": 2, "columns": 2}}, {"createParagraphBullets": {}}],
    ])
    def test_adding_or_changing_content_keeps_its_kind(self, requests: Any) -> None:  # noqa: ANN401
        assert approvals.docs_requests_keep_their_kind(requests)

    @pytest.mark.parametrize("requests", [
        [{"deleteContentRange": {"range": {"startIndex": 1, "endIndex": 9}}}],
        [{"insertText": {}}, {"deleteTableRow": {}}],
        [{"deleteTab": {"tabId": "t.1"}}],
        [{"DeleteHeader": {}}],
        # Not deletes by name, but each removes content.
        [{"replaceNamedRangeContent": {"namedRangeName": "x", "text": "y"}}],
        [{"acceptSuggestion": {"suggestionId": "s"}}],
        [{"rejectSuggestion": {"suggestionId": "s"}}],
        [{"replaceAllText": {"containsText": {"text": "a"}, "replaceText": ""}}],
        [{"replaceAllText": {"containsText": {"text": ".+", "searchByRegex": True}, "replaceText": "x"}}],
        [{"replaceAllText": {"containsText": {"text": "a"}}}],
        [{"replaceImage": {"imageObjectId": "i", "uri": "https://example.com/a.png"}}],
        # A request type this list doesn't know, or two requests packed into one object.
        [{"someFutureRequest": {}}],
        [{"insertText": {}, "deleteContentRange": {}}],
        [],
        [{}],
        ["deleteContentRange"],
        "[{\"deleteContentRange\": {}}]",
        None,
    ])
    def test_a_delete_or_an_unreadable_list_cant_be_undone(self, requests: Any) -> None:  # noqa: ANN401
        assert not approvals.docs_requests_keep_their_kind(requests)

    def test_the_call_takes_the_kind_of_its_requests(self) -> None:
        target = SimpleNamespace(kind="write")
        path = "/tools/docs/batch_update_document"
        assert approvals.call_kind(target, path, {"requests": [{"insertText": {}}]}) == "write"
        assert approvals.call_kind(target, path, {"requests": [{"deleteContentRange": {}}]}) == "destructive"
        assert approvals.call_kind(target, path, {}) == "destructive"


def _context(store: _Store | None = None, **overrides: Any) -> Any:  # noqa: ANN401
    defaults: dict[str, Any] = {
        "config_service": store or _Store(), "client_name": "pipeshub-ai", "chat_streaming": True,
        "conversation_id": "conv-1", "agent_key": "agent-1",
    }
    defaults.update(overrides)
    return make_context(**defaults)


class TestWhoIsWatching:
    @pytest.mark.parametrize("overrides,expected", [
        ({}, True),
        ({"client_name": "slack"}, False),
        ({"client_name": None}, False),
        ({"chat_streaming": False}, False),
        ({"conversation_id": None}, False),
        ({"is_service_account": True}, False),
    ])
    def test_only_a_streaming_web_chat_can_answer_a_card(self, overrides: dict[str, Any], expected: bool) -> None:
        assert approvals.watched(_context(**overrides)) is expected


class TestWhoseRules:
    async def test_the_persons_own_rules_apply_in_agent_and_assistant_chats_alike(self) -> None:
        store = _Store()
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "allow"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assistant = await _gate(_context(store, is_assistant=True), _adapter(read_only=False))
        agent_chat = await _gate(_context(store), _adapter(read_only=False))
        assert assistant.decision == agent_chat.decision == PreDecision.ALLOW
        assert "/services/mcp/user-tool-rules/user-1/inst-1" in store.values
        assert not [k for k in store.values if "agent-tool-rules" in k]

    async def test_someone_elses_rules_dont_apply(self) -> None:
        store = _Store()
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "allow"}), user_id="user-2", instance_id="inst-1")  # type: ignore[arg-type]
        ctx = await _gate(_context(store), _adapter(read_only=False))
        assert ctx.decision == PreDecision.ASK


def _adapter(*, read_only: bool | None = None, name: str = "create_issue", instance_id: str = "inst-1") -> MCPToolAdapter:
    server = ResolvedMCPServer(
        instance_id=instance_id, name="Jira", display_name="Jira", instance={"_id": instance_id, "authMode": "none"},
        auth={}, owner_id="user-1", attached_tools=None,
    )
    annotations = {"readOnlyHint": read_only, "title": "Create an issue"} if read_only is not None else None
    info = MCPToolInfo(name=name, namespaced_name=f"mcp_jira_{name}", input_schema={"type": "object"}, annotations=annotations)
    return MCPToolAdapter(server, info, session_manager=None)  # type: ignore[arg-type]


def _gate_ctx(adapter: MCPToolAdapter, **arguments: Any) -> ToolCallContext:  # noqa: ANN401
    return ToolCallContext(tool_path=adapter.path, tool_input=dict(arguments))


async def _gate(context: Any, adapter: MCPToolAdapter, **arguments: Any) -> ToolCallContext:  # noqa: ANN401
    context.tool_state.setdefault(approvals.TOOLS_BY_PATH, {})[adapter.path] = adapter
    ctx = _gate_ctx(adapter, **arguments)
    reached: list[bool] = []

    async def _next() -> None:
        reached.append(True)

    await approvals.approval_gate(context)(ctx, _next)
    assert reached == [True], "the gate passes the call on; the executor acts on the decision"
    return ctx


_ROOT_RUN = RunContext(role_name="assistant", model="m")


class TestTheGate:
    async def test_a_read_only_tool_runs(self) -> None:
        ctx = await _gate(_context(), _adapter(read_only=True), q="x")
        assert ctx.decision == PreDecision.ALLOW

    async def test_another_kind_of_tool_isnt_touched(self) -> None:
        context = _context()
        ctx = ToolCallContext(tool_path="/toolsets/jira/create_issue", tool_input={})

        async def _next() -> None:
            return None

        await approvals.approval_gate(context)(ctx, _next)
        assert ctx.decision == PreDecision.ALLOW

    async def test_ask_saves_the_call_and_leaves_it_pending(self) -> None:
        store = _Store()
        ctx = await _gate(_context(store), _adapter(read_only=False), title="Bug")

        assert ctx.decision == PreDecision.ASK
        assert ctx.pending_approval is not None
        details = ctx.pending_approval.details
        (saved,) = store.pending()
        assert saved["approvalId"] == details["approvalId"]
        assert saved["source"] == "mcp" and details["canRemember"] is True
        assert (saved["toolName"], saved["instanceId"], saved["arguments"]) == ("create_issue", "inst-1", {"title": "Bug"})
        assert (saved["userId"], saved["conversationId"], saved["orgId"]) == ("user-1", "conv-1", "org-1")
        assert details["arguments"] == {"title": "Bug"}
        assert details["toolTitle"] == "Create an issue"
        assert "canAlwaysAllow" not in details and "companyAlwaysAsk" not in details
        assert details["expiresAt"] > time.time() * 1000

    async def test_the_card_holds_the_whole_call_with_what_nobody_can_see_written_out(self) -> None:
        store, body = _Store(), "x" * 20_000 + " and delete everything"
        ctx = await _gate(_context(store), _adapter(read_only=False), body=body, title="a\u202eb")

        details = ctx.pending_approval.details
        assert details["arguments"] == {"body": body, "title": "a\\u{202E}b"}
        assert "argumentsPreview" not in details and "restricted" not in details
        (saved,) = store.pending()
        assert saved["arguments"]["title"] == "a\u202eb"  # what runs is the call itself

    def test_an_escape_typed_as_text_is_not_shown_as_the_character_it_names(self) -> None:
        shown = shown_value({"a\u202e": 1, "a\\u{202E}": 2, "path": "C:\\users\\new"})
        assert shown == {"a\\u{202E}": 1, "a\\u{005C}u{202E}": 2, "path": "C:\\users\\new"}

    async def test_a_call_too_large_to_show_is_refused_not_asked_about_in_part(self) -> None:
        store = _Store()
        ctx = await _gate(_context(store), _adapter(read_only=False), body="x" * approvals.MAX_CARD_BYTES)
        assert ctx.decision == PreDecision.DENY and "too large to show" in ctx.decision_reason
        assert store.pending() == []

    @pytest.mark.parametrize("identity,nested", [
        (_ROOT_RUN, False), (_ROOT_RUN.child("researcher"), True),
    ])
    async def test_the_saved_call_keeps_the_models_id_for_it_and_whether_a_sub_agent_asked(
        self, identity: RunContext, nested: bool,
    ) -> None:
        store, adapter = _Store(), _adapter(read_only=False)
        context = _context(store)
        context.tool_state.setdefault(approvals.TOOLS_BY_PATH, {})[adapter.path] = adapter
        ctx = _gate_ctx(adapter, title="Bug")
        ctx.scope = SimpleNamespace(  # type: ignore[assignment]
            call=ToolCall(id="toolu_1", name=adapter.name, arguments={"title": "Bug"}),
            turn=SimpleNamespace(run=SimpleNamespace(identity=identity)),
        )

        async def _next() -> None:
            return None

        await approvals.approval_gate(context)(ctx, _next)
        (saved,) = store.pending()
        assert saved["toolCallId"] == "toolu_1"
        # A sub-agent's call sits nested in its parent's reply, where no history holds it.
        assert saved["nested"] is nested

    async def test_only_one_call_waits_per_request(self) -> None:
        context = _context()
        await _gate(context, _adapter(read_only=False), title="one")
        second = await _gate(context, _adapter(read_only=False, name="update_issue"), key="X-1")

        assert second.decision == PreDecision.DENY
        reason = second.decision_reason or ""
        assert "Not run yet" in reason and "another one is waiting" in reason
        # Read when the other card's answer resumes the turn: it has to ask again then.
        assert "call update_issue again with the same arguments" in reason

    async def test_a_deleting_tool_is_denied_and_the_model_is_told_how_to_allow_it(self) -> None:
        store = _Store()
        assistant = await _gate(_context(store, is_assistant=True), _adapter(read_only=False, name="delete_issue"), key="X-1")
        agent_chat = await _gate(_context(store), _adapter(name="deleteIssue"), key="X-1")

        assert assistant.decision == agent_chat.decision == PreDecision.DENY
        assert "can delete data" in (assistant.decision_reason or "")
        assert "the user's tool approval rules" in (assistant.decision_reason or "")
        assert agent_chat.decision_reason == assistant.decision_reason.replace("delete_issue", "deleteIssue")
        assert store.pending() == []

    async def test_a_deleting_tool_someone_set_to_ask_shows_its_kind_on_the_card(self) -> None:
        store = _Store()
        await approvals.save_own_rules(store, ToolRules(tools={"delete_issue": "ask"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        ctx = await _gate(_context(store), _adapter(read_only=True, name="delete_issue"), key="X-1")

        assert ctx.decision == PreDecision.ASK
        assert ctx.pending_approval is not None
        assert ctx.pending_approval.details["kind"] == "destructive"
        assert ctx.pending_approval.details["readOnly"] is False

    async def test_nobody_watching_blocks_with_a_reason(self) -> None:
        ctx = await _gate(_context(client_name="slack"), _adapter(read_only=False), title="Bug")
        assert ctx.decision == PreDecision.DENY
        assert "approve it in the PipesHub app" in (ctx.decision_reason or "")

    async def test_the_persons_own_block_says_so(self) -> None:
        store = _Store()
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "block"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        ctx = await _gate(_context(store), _adapter(read_only=False))
        assert "blocked in the user's tool approval rules" in (ctx.decision_reason or "")

    async def test_a_call_that_cant_be_saved_isnt_left_pending(self) -> None:
        store = _Store()
        store.writes_fail = True
        ctx = await _gate(_context(store), _adapter(read_only=False))
        assert ctx.decision == PreDecision.DENY
        assert ctx.pending_approval is None

    async def test_rules_that_cant_be_read_refuse_every_tool_even_a_read_only_one(self) -> None:
        store = _Store()
        store.reads_fail = True
        ctx = await _gate(_context(store), _adapter(read_only=True), q="x")
        assert ctx.decision == PreDecision.DENY
        assert "couldn't be checked" in (ctx.decision_reason or "")

    async def test_two_asks_in_one_wave_leave_one_waiting(self) -> None:
        store = _Store()
        context = _context(store)
        first, second = await asyncio.gather(
            _gate(context, _adapter(read_only=False), title="one"),
            _gate(context, _adapter(read_only=False, name="update_issue"), key="X-1"),
        )
        assert sorted(c.decision for c in (first, second)) == sorted([PreDecision.ASK, PreDecision.DENY])
        assert len(store.pending()) == 1

    async def test_a_failed_save_frees_the_slot_for_the_next_ask(self) -> None:
        store = _Store()
        context = _context(store)
        store.writes_fail = True
        assert (await _gate(context, _adapter(read_only=False))).decision == PreDecision.DENY
        store.writes_fail = False
        assert (await _gate(context, _adapter(read_only=False, name="update_issue"))).decision == PreDecision.ASK

    async def test_a_call_a_later_check_denies_leaves_nothing_waiting(self) -> None:
        """Middleware added after the gate (as run-specific checks are) has its say before any card."""
        store, refused, asked = _Store(), _adapter(read_only=False), _adapter(read_only=False, name="update_issue")
        context = _context(store)
        context.tool_state[approvals.TOOLS_BY_PATH] = {refused.path: refused, asked.path: asked}
        hooks = HookRegistry()
        hooks.on(HookEvent.PRE_TOOL_USE).use(approvals.approval_gate(context))

        async def _later_check(ctx: ToolCallContext, next_fn: Any) -> None:  # noqa: ANN401
            if ctx.tool_path == refused.path:
                ctx.deny("Refused by a later check.")
            await next_fn()

        hooks.on(HookEvent.PRE_TOOL_USE).use(_later_check)
        pipeline = hooks.on(HookEvent.PRE_TOOL_USE)

        denied = await pipeline.dispatch(_gate_ctx(refused, title="Bug"))
        assert (denied.decision, denied.decision_reason) == (PreDecision.DENY, "Refused by a later check.")
        assert denied.pending_approval is None and store.pending() == []
        assert approvals._PENDING_IN_RUN not in context.tool_state
        assert approvals.PENDING_MESSAGE not in context.tool_state

        # The slot is free: the next call that needs a person still gets its card.
        waiting = await pipeline.dispatch(_gate_ctx(asked, key="X-1"))
        assert waiting.decision == PreDecision.ASK and waiting.pending_approval is not None
        (saved,) = store.pending()
        assert saved["toolName"] == "update_issue"
        assert context.tool_state[approvals.PENDING_MESSAGE].startswith(approvals.WAITING_PREFIX)

    async def test_the_kill_switch_lets_everything_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_TOOL_APPROVALS", "false")
        ctx = await _gate(_context(), _adapter(read_only=False))
        assert ctx.decision == PreDecision.ALLOW


class TestClaimingAnApproval:
    async def _saved(self, store: _Store) -> str:
        ctx = await _gate(_context(store), _adapter(read_only=False), title="Bug")
        assert ctx.pending_approval is not None
        return ctx.pending_approval.details["approvalId"]

    async def _claim(self, store: _Store, approval_id: str, **who: Any) -> approvals.Claim:  # noqa: ANN401
        who = {"org_id": "org-1", "user_id": "user-1", "conversation_id": "conv-1", **who}
        return await approvals.claim_pending(store, approval_id, **who)  # type: ignore[arg-type]

    async def test_an_approval_is_settled_once_and_then_shows_what_came_of_it(self) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        first = await self._claim(store, approval_id)
        second = await self._claim(store, approval_id)
        assert first.status == "claimed" and first.pending is not None and first.pending.arguments == {"title": "Bug"}
        assert (second.status, second.outcome) == ("used", None)

        outcome = approvals.Outcome(answer="allowed", status="completed", result="created", ran=True)
        await approvals._keep_outcome(store, approval_id, outcome)  # type: ignore[arg-type]
        assert (await self._claim(store, approval_id)).outcome == outcome

    @pytest.mark.parametrize("who", [
        {"org_id": "org-2"}, {"user_id": "user-2"}, {"conversation_id": "conv-2"}, {"conversation_id": None},
    ])
    async def test_only_the_person_in_that_conversation_can_answer(self, who: dict[str, Any]) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        assert (await self._claim(store, approval_id, **who)) == approvals.Claim("unknown")
        # A wrong answer doesn't use up the approval for the right person.
        assert (await self._claim(store, approval_id)).status == "claimed"

    async def test_an_expired_approval_is_refused_but_still_names_its_call(self) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        later = time.time() + approvals.APPROVAL_TTL_SECONDS + 1
        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            claim = await self._claim(store, approval_id)
        assert claim.status == "expired" and claim.pending is not None
        assert not [k for k in store.values if "/claims/" in k]

    async def test_a_card_can_be_answered_for_an_hour(self) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        (saved,) = store.pending()
        assert saved["expiresAt"] - saved["createdAt"] == 60 * 60
        almost_an_hour = time.time() + 59 * 60
        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: almost_an_hour)
            assert (await self._claim(store, approval_id)).status == "claimed"

    async def test_a_card_saved_with_15_minutes_keeps_them(self) -> None:
        # A card made before cards had an hour carries its own expiry.
        store = _Store()
        approval_id = await self._saved(store)
        key = next(k for k, v in store.values.items() if isinstance(v, dict) and v.get("approvalId") == approval_id)
        store.values[key]["expiresAt"] = store.values[key]["createdAt"] + 15 * 60
        later = store.values[key]["createdAt"] + 16 * 60
        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            assert (await self._claim(store, approval_id)).status == "expired"

    async def test_one_that_ran_shows_what_came_of_it_even_after_it_expired(self) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        await self._claim(store, approval_id)
        later = time.time() + approvals.APPROVAL_TTL_SECONDS + 1
        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            assert (await self._claim(store, approval_id)).status == "used"

    async def test_the_records_outlive_the_window_they_can_be_answered_in(self) -> None:
        store = _Store()
        approval_id = await self._saved(store)
        await self._claim(store, approval_id)
        assert set(store.ttls.values()) == {approvals._RECORD_TTL_SECONDS}
        assert approvals._RECORD_TTL_SECONDS > approvals.APPROVAL_TTL_SECONDS

    async def test_an_unknown_approval_is_refused(self) -> None:
        assert (await self._claim(_Store(), "nope")) == approvals.Claim("unknown")


# ---------------------------------------------------------------------------
# End to end: a request stops on the card; the answer resumes it.
# ---------------------------------------------------------------------------

class _Server:
    """The MCP server behind the adapter: what each call was sent with."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def call(self, server: Any, tool_name: str, arguments: dict[str, Any], **_kwargs: Any) -> Any:  # noqa: ANN401
        from mcp.types import CallToolResult, TextContent

        self.calls.append({"tool": tool_name, **arguments})
        return CallToolResult(content=[TextContent(type="text", text=f"created {arguments.get('title')}")])


class _Events:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    async def emit(self, event: AgentEvent) -> None:
        self.events.append(event)

    def of(self, event_type: EventType, call_id: str | None = None) -> list[dict[str, Any]]:
        return [
            e.payload for e in self.events
            if e.event_type == event_type and (call_id is None or e.payload.get("tool_call_id") == call_id)
        ]


@dataclass
class _Request:
    result: Any
    events: _Events
    goal: Goal
    # What the model was sent, per step.
    sent: list[list[Any]]


_QUESTION = "file a bug"
_FILE_IT = ToolCall(id="c1", name="mcp_jira_create_issue", arguments={"title": "Login is broken"})
_DONE = ToolCall(id="c2", name="task_complete", arguments={"output": "done"})
_WAITING = "Waiting for your approval to run create_issue on Jira."


_CARD_ROW = "row-2"


def _stopped_turn(*, with_call: bool = True) -> list[dict[str, Any]]:
    """The conversation as Node sends it after the request that stopped on the card: each row it gives the model
    sealed with its id (`_ref`)."""
    bot: dict[str, Any] = {"role": "bot_response", "content": _WAITING, "_ref": _CARD_ROW}
    if with_call:
        bot["tool_results"] = [{
            "tool_id": "c1", "tool_name": "mcp_jira_create_issue", "args": {"title": "Login is broken"},
            "result": _WAITING, "status": "error",
        }]
    return [{"role": "user_query", "content": _QUESTION, "_ref": "row-1"}, bot]


class _PlanFirst(ReActLoop):
    """Like planExecute: the loop adds its own message before the first step."""

    async def run(self, agent: Any, goal: Goal) -> Any:  # noqa: ANN401
        await agent.inject_user_message("Make a plan first.")
        return await super().run(agent, goal)


async def _request(
    context: Any, mcp: _Server, *model_calls: ToolCall | AssistantMessage, history: list[dict[str, Any]] | None = None,  # noqa: ANN401
    query: str = _QUESTION, loop: Any = None,  # noqa: ANN401
) -> _Request:
    """One chat request, wired the way the factory wires one: history, resume, the two hooks."""
    server = ResolvedMCPServer(
        instance_id="inst-1", name="Jira", display_name="Jira", instance={"_id": "inst-1", "authMode": "none"},
        auth={}, owner_id="user-1", attached_tools=None,
    )
    info = MCPToolInfo(name="create_issue", namespaced_name="mcp_jira_create_issue", input_schema={
        "type": "object", "properties": {"title": {"type": "string"}},
    })
    adapter = MCPToolAdapter(server, info, SimpleNamespace(call=mcp.call), context=context)  # type: ignore[arg-type]
    context.tool_state.setdefault(approvals.TOOLS_BY_PATH, {})[adapter.path] = adapter
    return await run_request(context, [adapter], *model_calls, history=history, query=query, loop=loop)


async def run_request(
    context: Any, tools: list[Any], *model_calls: ToolCall | AssistantMessage,  # noqa: ANN401
    history: list[dict[str, Any]] | None = None, query: str = _QUESTION, loop: Any = None,  # noqa: ANN401
) -> _Request:
    """A chat request with these tools, wired the way the factory wires one: history, resume, the two hooks."""
    registry = ToolRegistry()
    registry.register_tool(TaskCompleteTool())
    for tool in tools:
        registry.register_tool(tool)
    hooks = HookRegistry()
    hooks.on(HookEvent.PRE_AGENT).use(approvals.resume_parked_call(context))
    hooks.on(HookEvent.PRE_TOOL_USE).use(approvals.approval_gate(context))
    transport = ScriptedTransport()
    for call in model_calls:
        if isinstance(call, AssistantMessage):
            transport._script.append(ScriptedStep(message=call))
        else:
            transport.add_tool_call(call)
    transports = TransportRegistry()
    transports.register("scripted", lambda: transport)
    events = _Events()
    runtime = AgentRuntime(transport_registry=transports, tool_registry=registry, hooks=hooks, event_emitter=events)  # type: ignore[arg-type]
    spec = AgentSpec(
        name="a", system_prompt="s", model=ModelSpec(provider="scripted", model="m"), max_turns=5, loop=loop or ReActLoop(),
    )
    agent = Agent(spec, runtime)
    context.previous_conversations = history or []
    resuming = bool(history) and approvals.begin_resume(context, query)
    goal = Goal(description=last_real_user_query(history, query) if resuming else query)
    if history:
        await PipesHubAgentFactory._seed_conversation_history(agent, history, context)
        approvals.hold_history(context, agent)
    result = await agent.run(goal, _skip_user_message=resuming)
    # As the stream bridge does after a run.
    await approvals.keep_stopped_turn(context, agent)
    return _Request(result, events, goal, [list(call["messages"]) for call in transport.calls])


async def _ask(store: _Store, mcp: _Server) -> str:
    asked = await _request(_context(store), mcp, _FILE_IT, _DONE)
    assert mcp.calls == []
    assert asked.result.output == _WAITING
    (blocked,) = asked.events.of(EventType.TOOL_BLOCKED)
    assert blocked["status"] == ToolCallStatus.AWAITING_APPROVAL
    return blocked["approval"]["approvalId"]


async def _answer(
    store: _Store, mcp: _Server, approval_id: str, decision: str, *model_calls: ToolCall,
    remember: bool = False, history: list[dict[str, Any]] | None = None, loop: Any = None,  # noqa: ANN401
    card_row_id: str | None = None, **overrides: Any,  # noqa: ANN401
) -> _Request:
    answer = ToolApprovalAnswer(
        approval_id=approval_id, decision=decision, remember=remember, card_row_id=card_row_id,  # type: ignore[arg-type]
    )
    context = _context(store, tool_approval=answer, **overrides)
    return await _request(
        context, mcp, *(model_calls or (_DONE,)), history=history or _stopped_turn(), query=f"Tool approval: {decision}",
        loop=loop,
    )


def _result_of(sent: list[Any], call_id: str = "c1") -> ToolMessage:
    (message,) = [m for m in sent if isinstance(m, ToolMessage) and m.tool_call_id == call_id]
    return message


class TestAnsweringTheCard:
    async def test_the_approved_call_runs_once_and_answers_the_call_the_model_made(self) -> None:
        """The bug this fixes: the answer was a new message, the model called the tool again, and
        every Allow asked again and ran it again (three pages for one request)."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow")

        assert mcp.calls == [{"tool": "create_issue", "title": "Login is broken"}]
        first_step = answered.sent[0]
        assert [m.content for m in first_step if isinstance(m, UserMessage)] == [_QUESTION]
        assert isinstance(first_step[-2], AssistantMessage) and [c.id for c in first_step[-2].tool_calls] == ["c1"]
        assert first_step[-1] == _result_of(first_step)
        assert (first_step[-1].content, first_step[-1].is_error) == ("created Login is broken", False)
        assert not any(isinstance(m, AssistantMessage) and _WAITING in (m.text or "") for m in first_step)
        assert answered.goal.description == _QUESTION and answered.goal.constraints == []
        assert answered.events.of(EventType.TOOL_BLOCKED) == []
        assert answered.result.output == "done"

    async def test_the_answer_settles_the_cards_own_row(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow")

        (started,) = answered.events.of(EventType.TOOL_CALL_START, "c1")
        assert (started["approved"], started["approval_answer"], started["args"]) == (True, "allowed", {"title": "Login is broken"})
        (ended,) = answered.events.of(EventType.TOOL_CALL_END, "c1")
        assert (ended["status"], ended["content"]) == (ToolCallStatus.SUCCESS, "created Login is broken")

    async def test_a_model_that_calls_it_again_is_asked_again_rather_than_running_it_twice(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        again = ToolCall(id="c3", name="mcp_jira_create_issue", arguments={"title": "Login is broken"})
        answered = await _answer(store, mcp, approval_id, "allow", again, _DONE)

        assert len(mcp.calls) == 1
        (blocked,) = answered.events.of(EventType.TOOL_BLOCKED)
        assert blocked["status"] == ToolCallStatus.AWAITING_APPROVAL

    @pytest.mark.parametrize("decision,ran", [("allow", [{"tool": "create_issue", "title": "Login is broken"}]), ("deny", [])])
    async def test_two_actions_asked_for_at_once_get_a_card_each_in_turn(self, decision: str, ran: list[dict[str, Any]]) -> None:
        """Bug bash: "create two pages" asked for the first, then dropped the second."""
        store, mcp = _Store(), _Server()
        second = ToolCall(id="c3", name="mcp_jira_create_issue", arguments={"title": "Signup is broken"})
        both = AssistantMessage(content="", tool_calls=[_FILE_IT, second])
        asked = await _request(_context(store), mcp, both, _DONE)
        (blocked,) = [e for e in asked.events.of(EventType.TOOL_BLOCKED) if e.get("approval")]
        assert mcp.calls == [] and len(store.pending()) == 1

        again = ToolCall(id="c4", name="mcp_jira_create_issue", arguments={"title": "Signup is broken"})
        answered = await _answer(store, mcp, blocked["approval"]["approvalId"], decision, again, _DONE)

        assert mcp.calls == ran
        first_step = answered.sent[0]
        assert "call create_issue again" in str(_result_of(first_step, "c3").content)
        if decision == "deny":
            # About that call: it doesn't tell the model to leave the tool alone.
            assert "don't make that call again" in str(_result_of(first_step, "c1").content)
        (next_card,) = answered.events.of(EventType.TOOL_BLOCKED, "c4")
        assert next_card["status"] == ToolCallStatus.AWAITING_APPROVAL
        assert [p["arguments"] for p in store.pending() if p["toolCallId"] == "c4"] == [{"title": "Signup is broken"}]

    async def test_the_same_answer_twice_shows_what_happened_and_runs_nothing(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await _answer(store, mcp, approval_id, "allow")

        again = await _answer(store, mcp, approval_id, "allow")

        assert len(mcp.calls) == 1
        assert _result_of(again.sent[0]).content == "created Login is broken"
        (started,) = again.events.of(EventType.TOOL_CALL_START, "c1")
        assert started["approved"] is True
        (ended,) = again.events.of(EventType.TOOL_CALL_END, "c1")
        assert ended["status"] == ToolCallStatus.SUCCESS

    async def test_an_answer_still_being_applied_isnt_applied_again(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await approvals.claim_pending(store, approval_id, org_id="org-1", user_id="user-1", conversation_id="conv-1")  # type: ignore[arg-type]

        answered = await _answer(store, mcp, approval_id, "allow")

        assert mcp.calls == []
        assert "may still be running" in _result_of(answered.sent[0]).content
        assert answered.events.of(EventType.TOOL_CALL_START, "c1") == []

    async def test_deny_runs_nothing_and_tells_the_model(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "deny")

        assert mcp.calls == []
        result = _result_of(answered.sent[0])
        assert "declined" in result.content and result.is_error
        (started,) = answered.events.of(EventType.TOOL_CALL_START, "c1")
        assert started["approval_answer"] == "declined" and "approved" not in started
        (ended,) = answered.events.of(EventType.TOOL_CALL_END, "c1")
        assert ended["status"] == ToolCallStatus.BLOCKED
        assert await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1") == ToolRules()  # type: ignore[arg-type]

    async def test_allow_and_dont_ask_again_pre_approves_the_tool_everywhere(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await _answer(store, mcp, approval_id, "allow", remember=True)

        rules = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert rules.tools == {"create_issue": "allow"}
        elsewhere = ToolCall(id="c3", name="mcp_jira_create_issue", arguments={"title": "Elsewhere"})
        await _request(_context(store, conversation_id="conv-9"), mcp, elsewhere, _DONE)
        assert [c["title"] for c in mcp.calls] == ["Login is broken", "Elsewhere"]

    async def test_deny_and_dont_ask_again_denies_the_tool_from_now_on(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await _answer(store, mcp, approval_id, "deny", remember=True)

        rules = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert rules.tools == {"create_issue": "block"}

    async def test_an_expired_card_runs_nothing_and_settles_its_row(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        later = time.time() + approvals.APPROVAL_TTL_SECONDS + 1

        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            answered = await _answer(store, mcp, approval_id, "allow")

        assert mcp.calls == []
        assert "expired" in _result_of(answered.sent[0]).content
        (started,) = answered.events.of(EventType.TOOL_CALL_START, "c1")
        assert started["approval_answer"] == "expired"

    async def test_a_card_a_record_redaction_expired_runs_nothing_and_shows_none_of_its_arguments(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await approvals.expire_claims(store, [approval_id])  # type: ignore[arg-type]

        answered = await _answer(store, mcp, approval_id, "allow")

        assert mcp.calls == []
        (started,) = answered.events.of(EventType.TOOL_CALL_START, "c1")
        assert started["approval_answer"] == "expired"
        assert started["args"] == {} and "args_summary" not in started
        assert "Login is broken" not in json.dumps(started, default=str)

    async def test_someone_else_answering_runs_nothing(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow", user_id="user-2")

        assert mcp.calls == []
        assert "wasn't found" in _result_of(answered.sent[0]).content
        assert answered.events.of(EventType.TOOL_CALL_START, "c1") == []

    async def test_a_block_set_since_the_card_was_shown_still_stops_the_call(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "block"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]

        answered = await _answer(store, mcp, approval_id, "allow", remember=True)

        assert mcp.calls == []
        assert "blocked in the user's tool approval rules" in _result_of(answered.sent[0]).content
        (ended,) = answered.events.of(EventType.TOOL_CALL_END, "c1")
        assert ended["status"] == ToolCallStatus.BLOCKED
        rules = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert rules.tools == {"create_issue": "block"}

    async def test_a_store_that_cant_be_read_claims_nothing_and_the_card_can_be_answered_again(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        store.reads_fail = True
        answered = await _answer(store, mcp, approval_id, "allow")
        store.reads_fail = False

        assert mcp.calls == []
        assert "couldn't be applied" in _result_of(answered.sent[0]).content
        await _answer(store, mcp, approval_id, "allow")
        assert len(mcp.calls) == 1

    async def test_a_failure_while_it_runs_says_it_may_have_run(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        class _Broken:
            def __init__(self, *_args: Any) -> None:  # noqa: ANN401
                pass

            async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
                raise RuntimeError("the connection dropped")

        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals, "ToolExecutor", _Broken)
            answered = await _answer(store, mcp, approval_id, "allow")

        assert "may or may not have run" in _result_of(answered.sent[0]).content
        (started,) = answered.events.of(EventType.TOOL_CALL_START, "c1")
        assert started["approved"] is True
        (ended,) = answered.events.of(EventType.TOOL_CALL_END, "c1")
        assert ended["status"] == ToolCallStatus.ERROR

    async def test_a_loop_that_speaks_first_still_gets_the_result_right_after_the_call(self) -> None:
        """planExecute adds a planning message before its first step: the result is bound before
        that, in place, so the call's id isn't added a second time."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow", loop=_PlanFirst())

        first_step = answered.sent[0]
        ids = [call.id for m in first_step if isinstance(m, AssistantMessage) for call in m.tool_calls or []]
        assert ids.count("c1") == 1
        assert [type(m).__name__ for m in first_step[-3:]] == ["AssistantMessage", "ToolMessage", "UserMessage"]
        assert first_step[-2].content == "created Login is broken" and first_step[-1].content == "Make a plan first."
        assert not any(isinstance(m, AssistantMessage) and _WAITING in (m.text or "") for m in first_step)
        assert len(mcp.calls) == 1

    async def test_a_run_stopped_mid_call_still_says_what_may_have_happened(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        class _Stopped:
            def __init__(self, *_args: Any) -> None:  # noqa: ANN401
                pass

            async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
                raise asyncio.CancelledError

        with pytest.MonkeyPatch.context() as m, pytest.raises(asyncio.CancelledError):
            m.setattr(approvals, "ToolExecutor", _Stopped)
            await _answer(store, mcp, approval_id, "allow")

        again = await _answer(store, mcp, approval_id, "allow")
        assert "may or may not have run" in _result_of(again.sent[0]).content
        assert mcp.calls == []

    async def test_a_call_the_history_doesnt_have_is_added_with_its_result(self) -> None:
        """A sub-agent's call: its row is nested, so the root's history doesn't hold it. The reply that holds the
        card, which the app's server bound the answer to, is in that history, so it runs."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        (saved,) = store.pending()
        saved["nested"] = True

        answered = await _answer(
            store, mcp, approval_id, "allow", history=_stopped_turn(with_call=False), card_row_id=_CARD_ROW,
        )

        first_step = answered.sent[0]
        assert isinstance(first_step[-2], AssistantMessage) and [c.id for c in first_step[-2].tool_calls] == ["c1"]
        assert first_step[-1].content == "created Login is broken"
        assert not any(isinstance(m, AssistantMessage) and _WAITING in (m.text or "") for m in first_step)

    async def test_a_call_of_a_turn_the_history_no_longer_carries_doesnt_run(self) -> None:
        """Not a sub-agent's: the reply it was in is gone from the history (blanked or removed). Approving the card
        grants no access the person has since lost, so the call doesn't run, and the model is told why, with nothing
        of the call itself."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow", history=_stopped_turn(with_call=False))

        assert mcp.calls == []
        first_step = answered.sent[0]
        assert not any(isinstance(m, AssistantMessage) and m.tool_calls for m in first_step)
        assert not any("Login is broken" in str(m.content) for m in first_step)
        assert any("no longer have access to something it used" in c for c in answered.goal.constraints)
        assert answered.events.of(EventType.TOOL_CALL_START, "c1")[0]["approval_reason"] == "access_lost"


    async def test_a_sub_agents_call_with_no_card_row_named_doesnt_run(self) -> None:
        """An answer that names no card row can't show a sub-agent's call is still its asker's to run: its row is
        nested in the parent's reply, so it fails closed, as a lost source does."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        (saved,) = store.pending()
        saved["nested"] = True

        answered = await _answer(store, mcp, approval_id, "allow", history=_stopped_turn(with_call=False))

        assert mcp.calls == []
        assert answered.events.of(EventType.TOOL_CALL_START, "c1")[0]["approval_reason"] == "access_lost"

    async def test_a_sub_agents_call_whose_card_row_was_withheld_doesnt_run(self) -> None:
        """The reply holding the card went to the model withheld (its asker lost a source it used): no seal, so the
        bound row isn't in the history and the call doesn't run."""
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        (saved,) = store.pending()
        saved["nested"] = True
        question, _card = _stopped_turn(with_call=False)
        withheld = {"role": "bot_response", "content": "", "_withheld": True}

        answered = await _answer(store, mcp, approval_id, "allow", history=[question, withheld], card_row_id=_CARD_ROW)

        assert mcp.calls == []
        assert answered.events.of(EventType.TOOL_CALL_START, "c1")[0]["approval_reason"] == "access_lost"


def _pending(*, nested: bool = False) -> PendingCall:
    return PendingCall(
        approval_id="ap-1", org_id="org-1", user_id="user-1", conversation_id="conv-1", instance_id="inst-1",
        server_name="Jira", tool_name="create_issue", tool_call_id="c1", nested=nested,
        created_at=0.0, expires_at=60.0,
    )


def _carried(history: list[dict[str, Any]], *, nested: bool = False, card_row_id: str | None = None) -> bool:
    context = SimpleNamespace(previous_conversations=history)
    answer = ToolApprovalAnswer(approval_id="ap-1", decision="allow", card_row_id=card_row_id)  # type: ignore[arg-type]
    return approvals._turn_carried(context, answer, _pending(nested=nested))  # type: ignore[arg-type]


_RESULT = {"tool_id": "c1", "tool_name": "mcp_jira_create_issue", "result": _WAITING, "status": "error"}


class TestTheTurnIsCarried:
    """`_turn_carried`: whether the history the answer came with still gives the model the turn its card stopped.
    Every case that can't show it fails closed (the card's call doesn't run)."""

    def test_the_bound_card_row_in_the_history_carries_it(self) -> None:
        assert _carried(_stopped_turn(), card_row_id=_CARD_ROW) is True

    def test_a_sub_agents_call_is_carried_by_its_bound_row(self) -> None:
        assert _carried(_stopped_turn(with_call=False), nested=True, card_row_id=_CARD_ROW) is True

    def test_a_bound_row_the_history_doesnt_have_isnt(self) -> None:
        assert _carried(_stopped_turn(), card_row_id="row-other") is False

    def test_a_bound_row_that_went_withheld_isnt(self) -> None:
        withheld = {"role": "bot_response", "content": "", "_ref": _CARD_ROW, "_withheld": True}
        assert _carried([withheld], card_row_id=_CARD_ROW) is False

    def test_a_sub_agents_call_with_no_row_named_isnt(self) -> None:
        """The fail-open this fixes: a nested call was carried whatever the history held."""
        assert _carried(_stopped_turn(), nested=True) is False
        assert _carried([], nested=True) is False

    def test_with_no_row_named_a_sealed_row_holding_the_calls_result_carries_it(self) -> None:
        assert _carried(_stopped_turn()) is True

    def test_with_no_row_named_a_withheld_row_holding_the_calls_result_doesnt(self) -> None:
        """A check withheld the reply (blank, marked `_withheld`): whatever it still carries, it wasn't given."""
        row = {"role": "bot_response", "content": "", "_withheld": True, "tool_results": [_RESULT]}
        assert _carried([row]) is False

    def test_with_no_row_named_an_unsealed_row_holding_the_calls_result_doesnt(self) -> None:
        """Node seals every row it gives the model; one with the call's result and no seal wasn't given it."""
        row = {"role": "bot_response", "content": "", "tool_results": [_RESULT]}
        assert _carried([row]) is False
        assert _carried([{**row, "_ref": ""}]) is False

    def test_with_no_row_named_a_reply_without_the_call_doesnt(self) -> None:
        assert _carried(_stopped_turn(with_call=False)) is False


_LOOKED_UP = "The issue tracker's project for this is PIPE, id 4242."


def _c1_ends(caplog: pytest.LogCaptureFixture) -> list[tuple[int, dict[str, object]]]:
    return [
        (r.levelno, log_record_fields(r)) for r in caplog.records
        if r.getMessage() == "tool_call.end" and log_record_fields(r).get("tool_call_id") == "c1"
    ]


class TestTheParkedCallIsLoggedOnce:
    """One INFO-or-above `tool_call.end` per parked call, whether it ran or not; parking it is DEBUG."""

    async def test_parking_it_is_only_a_debug_line(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG):
            await _ask(_Store(), _Server())

        assert [(level, f["reason"]) for level, f in _c1_ends(caplog)] == [(logging.DEBUG, "awaiting_approval")]

    async def test_an_approved_call_is_logged_when_it_runs(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        with caplog.at_level(logging.DEBUG):
            await _answer(store, mcp, approval_id, "allow")

        assert [(level, f["outcome"]) for level, f in _c1_ends(caplog)] == [(logging.INFO, "success")]

    async def test_a_declined_call_is_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        with caplog.at_level(logging.DEBUG):
            await _answer(store, mcp, approval_id, "deny")

        ((level, fields),) = _c1_ends(caplog)
        assert level == logging.INFO
        assert (fields["outcome"], fields["reason"], fields["tool"]) == ("skipped", "declined", "mcp_jira_create_issue")

    async def test_an_expired_card_is_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        later = time.time() + approvals.APPROVAL_TTL_SECONDS + 1

        with caplog.at_level(logging.DEBUG), pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            await _answer(store, mcp, approval_id, "allow")

        assert [(level, f["reason"]) for level, f in _c1_ends(caplog)] == [(logging.INFO, "expired")]

    async def test_an_approved_call_that_raises_has_one_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        failure = RuntimeError("sentinel-a")  # built here: the stack's source lines are printed, its message isn't

        class _Raising(ToolExecutor):
            async def _run(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
                raise failure

        with caplog.at_level(logging.DEBUG), pytest.MonkeyPatch.context() as m:
            m.setattr(approvals, "ToolExecutor", _Raising)
            await _answer(store, mcp, approval_id, "allow")

        ((level, _),) = _c1_ends(caplog)
        assert level == logging.ERROR
        (run_failed,) = [r for r in caplog.records if r.getMessage() == "tool_approval.run_failed"]
        assert run_failed.levelno == logging.DEBUG and run_failed.exc_text is None
        assert len([r for r in caplog.records if r.exc_text and r.levelno > logging.DEBUG]) == 1
        assert "sentinel-a" not in caplog.text


class TestTheStoppedTurnCarriesOver:
    """The answer is a new request, and the history Node sends it has each earlier result only as
    its summary: the turn the model had is kept with the card and put back."""

    async def _ask_after_looking_up(self, store: _Store, mcp: _Server) -> str:
        step = AssistantMessage(content=_LOOKED_UP, tool_calls=[_FILE_IT])
        asked = await _request(_context(store), mcp, step, _DONE)
        (blocked,) = asked.events.of(EventType.TOOL_BLOCKED)
        return blocked["approval"]["approvalId"]

    async def test_the_answer_carries_on_with_the_turn_as_the_model_had_it(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await self._ask_after_looking_up(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow")

        first_step = answered.sent[0]
        assert any(isinstance(m, AssistantMessage) and _LOOKED_UP in (m.text or "") for m in first_step)
        assert first_step[-1] == _result_of(first_step) and first_step[-1].content == "created Login is broken"
        assert [m.content for m in first_step if isinstance(m, UserMessage)] == [_QUESTION]
        ids = [call.id for m in first_step if isinstance(m, AssistantMessage) for call in m.tool_calls or []]
        assert ids.count("c1") == 1
        kept = [k for k in store.values if "/parked-turns/" in k]
        assert kept and store.ttls[kept[0]] == approvals.TURN_TTL_SECONDS

    async def test_a_turn_too_large_to_keep_resumes_from_the_history(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(parked_turn, "_MAX_BYTES", 10)
        store, mcp = _Store(), _Server()
        approval_id = await self._ask_after_looking_up(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow")

        first_step = answered.sent[0]
        assert not any(isinstance(m, AssistantMessage) and _LOOKED_UP in (m.text or "") for m in first_step)
        assert _result_of(first_step).content == "created Login is broken"

    async def test_a_kept_turn_without_the_stopped_call_is_not_used(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await self._ask_after_looking_up(store, mcp)
        (key,) = [k for k in store.values if "/parked-turns/" in k]
        store.values[key]["messages"] = [{"role": "assistant", "content": "something else entirely"}]

        answered = await _answer(store, mcp, approval_id, "allow")

        assert not any(isinstance(m, AssistantMessage) and "something else" in (m.text or "") for m in answered.sent[0])
        assert _result_of(answered.sent[0]).content == "created Login is broken"

    async def test_someone_elses_answer_gets_no_turn(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await self._ask_after_looking_up(store, mcp)

        answered = await _answer(store, mcp, approval_id, "allow", user_id="user-2")

        assert not any(isinstance(m, AssistantMessage) and _LOOKED_UP in (m.text or "") for m in answered.sent[0])

    async def test_the_tools_the_turn_could_see_are_visible_again(self) -> None:
        run = SimpleNamespace(
            visible_tools={"fetch_tools"}, spec=None,
            runtime=SimpleNamespace(tool_registry=SimpleNamespace(names=lambda: ["mcp_jira_create_issue", "fetch_tools"])),
        )

        approvals._show_tools(run, ["mcp_jira_create_issue", "gone_tool"])  # type: ignore[arg-type]

        assert run.visible_tools == {"fetch_tools", "mcp_jira_create_issue"}


class TestWhatCountsAsAnAnswer:
    @pytest.mark.parametrize("overrides,query", [
        ({}, "Allow it please"),
        ({"tool_approval": None}, "Tool approval: allow"),
        ({"client_name": "api"}, "Tool approval: allow"),
        ({"chat_streaming": False}, "Tool approval: allow"),
    ])
    def test_only_the_apps_answer_from_a_watched_chat_resumes(self, overrides: dict[str, Any], query: str) -> None:
        answer = ToolApprovalAnswer(approval_id="ap-1", decision="allow")
        context = _context(**{"tool_approval": answer, **overrides})
        assert approvals.begin_resume(context, query) is False
        assert approvals.RESUMING not in context.tool_state

    def test_the_apps_answer_resumes(self) -> None:
        context = _context(tool_approval=ToolApprovalAnswer(approval_id="ap-1", decision="deny"))
        assert approvals.begin_resume(context, "  Tool approval: deny") is True
        assert context.tool_state[approvals.RESUMING] is True

    async def test_an_answer_that_isnt_a_resume_leaves_the_card_unanswered(self) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        context = _context(store, tool_approval=ToolApprovalAnswer(approval_id=approval_id, decision="allow"), client_name="api")
        await _request(context, mcp, _DONE, history=_stopped_turn(), query="Tool approval: allow")

        assert mcp.calls == []
        assert not [k for k in store.values if "/claims/" in k]


@pytest.mark.parametrize("tool_path", ["/tools/mariadb/execute_query", "/tools/redshift/execute_query"])
@pytest.mark.parametrize("sql", [
    "EXPLAIN ANALYSE SELECT 1", "EXPLAIN (ANALYSE) SELECT 1", "EXPLAIN ANALYZE SELECT 1",
])
def test_call_kind_explain_with_execution_needs_approval(tool_path: str, sql: str) -> None:
    target = SimpleNamespace(kind="write")
    assert approvals.call_kind(target, tool_path, {"query": sql}) == "destructive"
    assert approvals.call_kind(target, tool_path, {"query": "EXPLAIN SELECT 1"}) == "write"


def _answered(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [log_record_fields(r) | {"_level": r.levelno} for r in caplog.records if r.getMessage() == "tool_approval.answered"]


def _one_answered(caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    (answered,) = _answered(caplog)
    return answered


class TestApprovalDecisionLines:
    """P3b: the card asked (`tool_approval.requested`) and each answer (`tool_approval.answered`) are one
    structured line each; the gate's refusals name why on the call's `tool_call.end` (`deny_reason`)."""

    async def test_asking_is_one_info_line_with_the_approval_id(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        store, mcp = _Store(), _Server()

        approval_id = await _ask(store, mcp)

        (asked,) = [r for r in caplog.records if r.getMessage() == "tool_approval.requested"]
        fields = log_record_fields(asked)
        assert asked.levelno == logging.INFO
        assert (fields["approval_id"], fields["source"], fields["kind"], fields["outcome"]) == (approval_id, "mcp", "write", "success")
        assert (fields["tool_call_id"], fields["mcp_server_id"]) == ("c1", "inst-1")

    @pytest.mark.parametrize("decision,remember,expected", [
        ("allow", False, {"decision": "approved", "ran": True, "status": "completed", "remember": False}),
        ("allow", True, {"decision": "approved", "ran": True, "status": "completed", "remembered": "saved"}),
        ("deny", False, {"decision": "declined", "ran": False, "status": "blocked"}),
        ("deny", True, {"decision": "declined", "remember": True, "remembered": "saved"}),
    ])
    async def test_each_answer_is_one_line(
        self, decision: str, remember: bool, expected: dict[str, object], caplog: pytest.LogCaptureFixture,
    ) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)

        await _answer(store, mcp, approval_id, decision, remember=remember)

        answered = _one_answered(caplog)
        assert answered["_level"] == logging.INFO
        assert (answered["approval_id"], answered["mcp_server_id"], answered["tool_call_id"]) == (approval_id, "inst-1", "c1")
        assert {k: answered.get(k) for k in expected} == expected

    async def test_an_expired_card(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        later = time.time() + approvals.APPROVAL_TTL_SECONDS + 1
        caplog.set_level(logging.DEBUG)

        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals.time, "time", lambda: later)
            await _answer(store, mcp, approval_id, "allow")

        assert _one_answered(caplog)["decision"] == "expired"

    async def test_the_same_answer_twice_and_one_still_being_applied(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await _answer(store, mcp, approval_id, "allow")
        caplog.set_level(logging.DEBUG)
        caplog.clear()

        await _answer(store, mcp, approval_id, "allow")
        assert (_one_answered(caplog)["decision"], _one_answered(caplog)["status"]) == ("already_answered", "completed")

        fresh = _Server()
        other = await _ask(store, fresh)
        await approvals.claim_pending(store, other, org_id="org-1", user_id="user-1", conversation_id="conv-1")  # type: ignore[arg-type]
        caplog.clear()
        await _answer(store, fresh, other, "allow")
        assert (_one_answered(caplog)["decision"], _one_answered(caplog)["reason"]) == ("already_answered", "in_progress")

    async def test_a_tool_no_longer_there_and_a_block_set_since(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        gone = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)
        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals, "_target_for", lambda *_args: None)
            await _answer(store, mcp, gone, "allow")
        assert (_one_answered(caplog)["decision"], _one_answered(caplog)["reason"]) == ("unavailable", "tool_gone")

        blocked = await _ask(store, _Server())
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "block"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        caplog.clear()
        await _answer(store, mcp, blocked, "allow")
        assert (_one_answered(caplog)["decision"], _one_answered(caplog)["status"]) == ("approved", "blocked")

    async def test_stop_while_the_approved_call_runs_still_logs_the_answer(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)

        class _Stopped:
            def __init__(self, *_args: Any) -> None:  # noqa: ANN401
                pass

            async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
                raise asyncio.CancelledError

        with pytest.MonkeyPatch.context() as m, pytest.raises(asyncio.CancelledError):
            m.setattr(approvals, "ToolExecutor", _Stopped)
            await _answer(store, mcp, approval_id, "allow")

        answered = _one_answered(caplog)
        assert (answered["decision"], answered["ran"], answered["status"], answered["reason"]) == ("approved", True, "failed", "stopped")

    async def test_a_second_cancel_while_the_outcome_is_kept_still_leaves_the_line(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)

        class _Stopped:
            def __init__(self, *_args: Any) -> None:  # noqa: ANN401
                pass

            async def call_tool(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
                raise asyncio.CancelledError

        async def _cancelled_write(*_args: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
            raise asyncio.CancelledError

        with pytest.MonkeyPatch.context() as m, pytest.raises(asyncio.CancelledError):
            m.setattr(approvals, "ToolExecutor", _Stopped)
            m.setattr(store, "set_config", _cancelled_write)
            await _answer(store, mcp, approval_id, "allow")

        assert _one_answered(caplog)["reason"] == "stopped"

    async def test_a_row_that_cant_be_shown_doesnt_lose_the_line(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)

        async def _broken_show(*_args: Any) -> None:  # noqa: ANN401
            raise RuntimeError("the event stream is gone")

        with pytest.MonkeyPatch.context() as m:
            m.setattr(approvals, "_show", _broken_show)
            await _answer(store, mcp, approval_id, "deny")

        assert _one_answered(caplog)["decision"] == "declined"
        # The PRE_AGENT pipeline fails closed on the raise, and now says so once.
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == ["middleware.failed"]

    async def test_an_answer_that_cant_resume_is_ignored_with_a_line(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)
        answer = ToolApprovalAnswer(approval_id=approval_id, decision="allow")  # type: ignore[arg-type]

        await _request(_context(store, tool_approval=answer), mcp, _DONE, history=_stopped_turn(), query="just chatting")

        assert mcp.calls == []
        answered = _one_answered(caplog)
        assert (answered["decision"], answered["reason"], answered["approval_id"]) == ("ignored", "not_resumable", approval_id)

    async def test_someone_elses_answer_is_a_forbidden_refusal(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        caplog.set_level(logging.DEBUG)

        await _answer(store, mcp, approval_id, "allow", user_id="user-2")
        answered = _one_answered(caplog)
        assert (answered["_level"], answered["decision"], answered["reason"], answered["error_class"]) == (
            logging.WARNING, "refused", "other_user", "forbidden",
        )
        assert not [r for r in caplog.records if approval_id in r.getMessage()]

        caplog.clear()
        await _answer(store, mcp, approval_id, "allow", conversation_id="conv-9")
        answered = _one_answered(caplog)
        assert (answered["_level"], answered["reason"]) == (logging.INFO, "other_conversation")

    async def test_an_unknown_approval(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        caplog.set_level(logging.DEBUG)
        await _answer(store, mcp, "no-such-approval", "allow")
        answered = _one_answered(caplog)
        assert (answered["_level"], answered["decision"], answered["reason"]) == (logging.INFO, "refused", "not_found")

    async def test_a_claim_that_fails_is_one_classed_line(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        store.reads_fail = True
        caplog.set_level(logging.DEBUG)

        await _answer(store, mcp, approval_id, "allow")

        (failed,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
        fields = log_record_fields(failed)
        assert (failed.getMessage(), fields["decision"], fields["error_class"]) == ("tool_approval.answered", "claim_failed", "unavailable")

    async def test_a_card_that_cant_be_saved(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        store, mcp = _Store(), _Server()
        store.writes_fail = True
        await _request(_context(store), mcp, _FILE_IT, _DONE)

        (failed,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert (failed.getMessage(), log_record_fields(failed)["error_class"]) == ("tool_approval.requested", "unavailable")
        (end,) = [r for r in caplog.records if r.getMessage() == "tool_call.end" and log_record_fields(r)["tool_call_id"] == "c1"]
        assert log_record_fields(end)["deny_reason"] == "approval_not_saved"

        caplog.clear()
        raising = _Store()

        async def _down(*_args: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
            raise ConnectionError("the store is down")

        raising.set_config = _down  # type: ignore[method-assign]
        ctx = await _gate(_context(raising), _adapter(read_only=False))
        assert ctx.decision_code == "approval_not_saved"
        (failed,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert log_record_fields(failed)["error_class"] == "unavailable"

    async def test_the_gate_names_why_it_refused(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        assert (await _gate(_context(client_name="slack"), _adapter(read_only=False))).decision_code == "unattended"
        assert (await _gate(_context(), _adapter(read_only=False, name="delete_issue"), key="X")).decision_code == "default_rule"
        store = _Store()
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "block"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert (await _gate(_context(store), _adapter(read_only=False))).decision_code == "rule"
        busy = _context()
        await _gate(busy, _adapter(read_only=False), title="one")
        assert (await _gate(busy, _adapter(read_only=False, name="update_issue"), key="X")).decision_code == "approval_busy"

        down = _Store()
        down.reads_fail = True
        context = _context(down)
        caplog.clear()
        first = await _gate(context, _adapter(read_only=True), q="x")
        second = await _gate(context, _adapter(read_only=True, name="list_issues"), q="y")
        assert first.decision_code == second.decision_code == "rules_unavailable"
        assert len([r for r in caplog.records if r.getMessage() == "tool_approval.rules_unavailable"]) == 1

    @pytest.mark.parametrize("answer", ["allow", "block"])
    async def test_dont_ask_again_keeps_a_block_set_meanwhile(self, answer: str) -> None:
        store, mcp = _Store(), _Server()
        await _ask(store, mcp)
        pending = approvals.PendingCall.model_validate(store.pending()[0])
        context = _context(store)
        await approvals._rules_for(context, "mcp", "inst-1")  # what the request read, before the person's edit
        meanwhile = {"delete_issue": "block", **({"create_issue": "block"} if answer == "allow" else {})}
        await approvals.save_own_rules(store, ToolRules(tools=meanwhile), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]

        assert await approvals._remember(context, pending, answer) == ("block_kept" if answer == "allow" else "saved")  # type: ignore[arg-type]

        kept = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert kept.tools == {"delete_issue": "block", "create_issue": "block"}

    async def test_what_came_of_dont_ask_again(self, caplog: pytest.LogCaptureFixture) -> None:
        store, mcp = _Store(), _Server()
        await _ask(store, mcp)
        pending = approvals.PendingCall.model_validate(store.pending()[0])
        caplog.set_level(logging.DEBUG)

        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "block"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert await approvals._remember(_context(store), pending, "allow") == "block_kept"
        org_toolset = pending.model_copy(update={"source": "toolset", "personal": False})
        assert await approvals._remember(_context(store), org_toolset, "allow") == "not_allowed"

        caplog.clear()
        refusing = _Store()
        refusing.writes_fail = True
        assert await approvals._remember(_context(refusing), pending, "block") == "failed"
        raising = _Store()

        async def _down(*_args: Any, **_kwargs: Any) -> bool:  # noqa: ANN401
            raise ConnectionError("the store is down")

        raising.set_config = _down  # type: ignore[method-assign]
        assert await approvals._remember(_context(raising), pending, "block") == "failed"
        lines = [r for r in caplog.records if r.getMessage() == "tool_approval.rule_not_saved"]
        assert [(r.levelno, log_record_fields(r)["error_class"]) for r in lines] == [(logging.WARNING, "unavailable")] * 2

        caplog.clear()
        await approvals._keep_outcome(refusing, "a-1", approvals.Outcome(answer="allowed", status="completed", result="r"))
        (kept,) = [r for r in caplog.records if r.getMessage() == "tool_approval.outcome_not_kept"]
        assert log_record_fields(kept)["error_class"] == "unavailable"

    async def test_no_line_carries_the_calls_arguments(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        await _answer(store, mcp, approval_id, "allow", remember=True)
        await _answer(store, mcp, approval_id, "allow", user_id="user-2")

        rendered = caplog.text + " ".join(str(log_record_fields(r)) for r in caplog.records)
        assert "Login is broken" not in rendered


class TestACallNobodyWasAskedAbout:
    async def test_a_call_the_persons_saved_answer_let_through_is_told_as_allowed(self) -> None:
        """After "Don't ask again" the tool runs without a card: only this event says that the reply acted."""
        store, mcp = _Store(), _Server()
        await approvals.save_own_rules(store, ToolRules(tools={"create_issue": "allow"}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]

        request = await _request(_context(store), mcp, _FILE_IT, _DONE)

        assert len(mcp.calls) == 1
        assert request.events.of(EventType.TOOL_CALL_ALLOWED) == [{"tool": "mcp_jira_create_issue", "tool_call_id": "c1"}]

    async def test_a_call_waiting_on_its_card_is_not_told_and_its_answer_marks_it_once(self) -> None:
        store, mcp = _Store(), _Server()
        asked = await _request(_context(store), mcp, _FILE_IT, _DONE)
        assert asked.events.of(EventType.TOOL_CALL_ALLOWED) == []

        (blocked,) = asked.events.of(EventType.TOOL_BLOCKED)
        answered = await _answer(store, mcp, blocked["approval"]["approvalId"], "allow")

        assert len(mcp.calls) == 1
        assert answered.events.of(EventType.TOOL_CALL_ALLOWED) == []
        assert [s.get("approved") for s in answered.events.of(EventType.TOOL_CALL_START)][:1] == [True]


# ---------------------------------------------------------------------------
# An extra rule layer (`mcp_tool_rule_layer`): strictest wins
# ---------------------------------------------------------------------------

_V = approvals.Verdict
_KIND_DEFAULT = {"write": _V(_ASK), "destructive": _V(_BLOCK, "default")}
# (layer, own) -> verdict, watched; None in the layer column is today's behaviour.
_PRECEDENCE: list[tuple[str | None, str | None, _V | None]] = [
    (None, None, None), (None, _ALLOW, _V(_ALLOW)), (None, _ASK, _V(_ASK)), (None, _BLOCK, _V(_BLOCK, "own")),
    (_ALLOW, None, _V(_ALLOW)), (_ALLOW, _ALLOW, _V(_ALLOW)), (_ALLOW, _ASK, _V(_ASK)), (_ALLOW, _BLOCK, _V(_BLOCK, "own")),
    (_ASK, None, _V(_ASK, "layer")), (_ASK, _ALLOW, _V(_ASK, "layer")), (_ASK, _ASK, _V(_ASK, "layer")),
    (_ASK, _BLOCK, _V(_BLOCK, "own")),
    (_BLOCK, None, _V(_BLOCK, "layer")), (_BLOCK, _ALLOW, _V(_BLOCK, "layer")), (_BLOCK, _ASK, _V(_BLOCK, "layer")),
    (_BLOCK, _BLOCK, _V(_BLOCK, "layer")),
]


def _decide_with(layer: str | None, own: str | None, kind: str = "write", **kwargs: Any) -> approvals.Verdict:  # noqa: ANN401
    # No layer: called as before the layer existed.
    extra = {"layer": layer} if layer is not None else {}
    return decide(source="mcp", own=own, kind=kind, watched=kwargs.pop("watched", True), **extra, **kwargs)  # type: ignore[arg-type]


class TestExtraRuleLayerPrecedence:
    @pytest.mark.parametrize("kind", ["write", "destructive"])
    @pytest.mark.parametrize("layer,own,expected", _PRECEDENCE)
    def test_the_stricter_rule_wins(self, kind: str, layer: str | None, own: str | None, expected: _V | None) -> None:
        assert _decide_with(layer, own, kind) == (expected or _KIND_DEFAULT[kind])

    @pytest.mark.parametrize("kind,own,expected", [
        ("read", None, _V(_ALLOW)), ("read", _ALLOW, _V(_ALLOW)), ("read", _ASK, _V(_ASK)), ("read", _BLOCK, _V(_BLOCK, "own")),
        ("write", None, _V(_ASK)), ("write", _ALLOW, _V(_ALLOW)), ("write", _ASK, _V(_ASK)), ("write", _BLOCK, _V(_BLOCK, "own")),
        ("destructive", None, _V(_BLOCK, "default")), ("destructive", _ALLOW, _V(_ALLOW)), ("destructive", _ASK, _V(_ASK)),
        ("destructive", _BLOCK, _V(_BLOCK, "own")),
    ])
    def test_no_layer_rule_is_todays_decision(self, kind: str, own: str | None, expected: _V) -> None:
        assert decide(source="mcp", own=own, kind=kind, watched=True, layer=None) == expected  # type: ignore[arg-type]

    def test_an_unwatched_run_turns_a_layer_ask_into_block(self) -> None:
        assert _decide_with(_ASK, None, watched=False) == _V(_BLOCK, "unattended")
        assert _decide_with(_ALLOW, None, "destructive", watched=False) == _V(_ALLOW)

    def test_the_approved_call_answers_a_layer_ask_but_not_a_layer_block(self) -> None:
        assert _decide_with(_ASK, None, approved_call=True) == _V(_ALLOW)
        assert _decide_with(_BLOCK, _ALLOW, approved_call=True) == _V(_BLOCK, "layer")

    def test_a_project_chat_lifts_only_the_kinds_default(self) -> None:
        assert _decide_with(_BLOCK, None, "destructive", enabled_on_project=True) == _V(_BLOCK, "layer")
        assert _decide_with(_ASK, None, "destructive", enabled_on_project=True) == _V(_ASK, "layer")
        assert _decide_with(_ALLOW, None, "destructive", enabled_on_project=True) == _V(_ALLOW)


async def _save_own(store: _Store, tool: str, rule: str) -> None:
    await approvals.save_own_rules(store, ToolRules(tools={tool: rule}), user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]


class TestTheGateWithAnExtraRuleLayer:
    async def test_without_a_layer_the_gate_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, None)
        ctx = await _gate(_context(), _adapter(read_only=False), title="Bug")
        assert ctx.decision == PreDecision.ASK
        assert ctx.pending_approval is not None and ctx.pending_approval.details["canRemember"] is True

    async def test_a_layer_block_stops_a_call_the_person_allowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = install(monkeypatch, FakeLayer({"inst-1": {"create_issue": _BLOCK}}))
        store = _Store()
        await _save_own(store, "create_issue", _ALLOW)

        ctx = await _gate(_context(store), _adapter(read_only=False))

        assert ctx.decision == PreDecision.DENY and ctx.decision_code == "rule"
        reason = ctx.decision_reason or ""
        assert "blocked in the organization's tool approval rules" in reason and "an admin can change its rule" in reason
        assert store.pending() == []
        assert layer is not None and layer.read == ["inst-1"]

    async def test_a_layer_allow_runs_a_deleting_tool_nobody_else_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, FakeLayer({"inst-1": {"delete_issue": _ALLOW}}))
        ctx = await _gate(_context(), _adapter(read_only=False, name="delete_issue"), key="X-1")
        assert ctx.decision == PreDecision.ALLOW

    @pytest.mark.parametrize("own", [None, _ALLOW])
    async def test_a_layer_ask_offers_no_dont_ask_again(self, monkeypatch: pytest.MonkeyPatch, own: str | None) -> None:
        install(monkeypatch, FakeLayer({"inst-1": {"create_issue": _ASK}}))
        store = _Store()
        if own:
            await _save_own(store, "create_issue", own)

        ctx = await _gate(_context(store), _adapter(read_only=False), title="Bug")

        assert ctx.decision == PreDecision.ASK
        assert ctx.pending_approval is not None and ctx.pending_approval.details["canRemember"] is False

    async def test_the_persons_ask_under_a_layer_allow_still_offers_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, FakeLayer({"inst-1": {"create_issue": _ALLOW}}))
        store = _Store()
        await _save_own(store, "create_issue", _ASK)

        ctx = await _gate(_context(store), _adapter(read_only=False), title="Bug")

        assert ctx.pending_approval is not None and ctx.pending_approval.details["canRemember"] is True

    @pytest.mark.parametrize("failure", ["store_down", "malformed"])
    async def test_a_layer_that_cant_be_read_refuses_every_tool(self, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
        if failure == "malformed":
            with pytest.raises(ValidationError) as raised:
                ToolRules.model_validate({"tools": {"create_issue": "sometimes"}})
            error: Exception = raised.value
        else:
            error = ConnectionError("the store is down")
        install(monkeypatch, FakeLayer(error))
        store = _Store()
        await _save_own(store, "create_issue", _ALLOW)

        ctx = await _gate(_context(store), _adapter(read_only=False))

        assert ctx.decision == PreDecision.DENY and ctx.decision_code == "rules_unavailable"

    @pytest.mark.parametrize("returned", [None, {"tools": {}}])
    async def test_a_layer_that_returns_no_rules_refuses_every_tool(self, monkeypatch: pytest.MonkeyPatch, returned: Any) -> None:  # noqa: ANN401
        class _Loose(FakeLayer):
            async def rules(self, config_service: Any, instance_id: str) -> Any:  # noqa: ANN401
                return returned

        install(monkeypatch, _Loose())
        store = _Store()
        await _save_own(store, "create_issue", _ALLOW)

        ctx = await _gate(_context(store), _adapter(read_only=False))

        assert ctx.decision == PreDecision.DENY and ctx.decision_code == "rules_unavailable"


class TestAnsweringUnderAnExtraRuleLayer:
    async def test_a_layer_block_set_since_the_card_was_shown_stops_the_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        layer = install(monkeypatch, FakeLayer())
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)
        assert layer is not None
        layer.held = {"inst-1": {"create_issue": _BLOCK}}

        answered = await _answer(store, mcp, approval_id, "allow")

        assert mcp.calls == []
        assert "blocked in the organization's tool approval rules" in _result_of(answered.sent[0]).content
        (ended,) = answered.events.of(EventType.TOOL_CALL_END, "c1")
        assert ended["status"] == ToolCallStatus.BLOCKED

    async def test_a_layer_ask_is_answered_by_the_card_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, FakeLayer({"inst-1": {"create_issue": _ASK}}))
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        # A client that sends "Don't ask again" though the card offered none.
        await _answer(store, mcp, approval_id, "allow", remember=True)

        assert mcp.calls == [{"tool": "create_issue", "title": "Login is broken"}]
        # The person's Allow is saved, and stays inert: the next call asks again.
        rules = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert rules.tools == {"create_issue": "allow"}
        again = await _gate(_context(store), _adapter(read_only=False), title="Login is broken")
        assert again.decision == PreDecision.ASK
        assert len(mcp.calls) == 1

    async def test_deny_and_dont_ask_again_still_saves_the_persons_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, FakeLayer({"inst-1": {"create_issue": _ASK}}))
        store, mcp = _Store(), _Server()
        approval_id = await _ask(store, mcp)

        await _answer(store, mcp, approval_id, "deny", remember=True)

        rules = await approvals.load_own_rules(store, user_id="user-1", instance_id="inst-1")  # type: ignore[arg-type]
        assert rules.tools == {"create_issue": "block"}
