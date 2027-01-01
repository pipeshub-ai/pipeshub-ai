"""A durable run decides each toolset call by what that call does to data, as today's loop does.

A tool that runs free-form SQL or a Google Docs batch is tagged ``write`` and starts at Allow, but one call of it can
delete data. ``ToolRulesPolicy`` classifies the call by its arguments (``tool_approvals.call_kind``) and asks for it;
an API action keeps the starting rules of an MCP tool.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.tool_approvals import (
    TOOLSET_TOOLS_BY_PATH,
    ApprovalTarget,
)
from app.agents.constants.toolset_constants import get_toolset_tool_rules_path
from app.harness.tool_rules import ToolRulesPolicy
from harness_core.effects.flow import AskDestination, ConversationGrants
from harness_core.kernel.core.messages import MALFORMED_TOOL_CALL_ARGS_KEY, ToolCall
from harness_core.kernel.durable.effects import classify_tool_effect
from harness_core.tools.base import Tag
from harness_core.tools.decorators import tool
from harness_core.tools.registry import ToolRegistry
from harness_core.tools.toolset import ToolsetBuilder
from tests.unit.agents.adapter.conftest import make_context

if TYPE_CHECKING:
    from app.agents.mcp.tool_kind import ToolKind
    from harness_core.effects.types import ToolEffect

_WRITE = [Tag("type", "write"), Tag("effect", "write")]
_INSTANCE = "inst-1"
_PLACE = AskDestination("place", "key-place")


class _Tools:
    @tool(path="/tools/mariadb/execute_query", short_description="Run SQL", description="Run SQL.", tags=_WRITE)
    async def mariadb(self, query: str) -> tuple[bool, str]:
        return True, "[]"

    @tool(path="/tools/redshift/execute_query", short_description="Run SQL", description="Run SQL.", tags=_WRITE)
    async def redshift(self, query: str) -> tuple[bool, str]:
        return True, "[]"

    @tool(path="/tools/docs/batch_update_document", short_description="Edit", description="Edit.", tags=_WRITE)
    async def docs(self, requests: list[dict[str, Any]]) -> tuple[bool, str]:
        return True, "{}"

    @tool(path="/tools/shop/change_order", short_description="Change", description="Change.", tags=_WRITE)
    async def shop(self, order: str) -> tuple[bool, str]:
        return True, "{}"


class _Store:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return self.values.get(key, default)


@pytest.fixture(autouse=True)
def _approvals_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOLSET_TOOL_APPROVALS", "true")
    monkeypatch.setattr("app.edition_config.organization_toolset_tool_rules", True, raising=False)


async def _policy(
    *, store: _Store | None = None, scoped: bool = False, defaults: str | None = None, kind: ToolKind = "write",
    project: bool = False, grants: ConversationGrants | None = None,
) -> ToolRulesPolicy:
    context = make_context(config_service=store or _Store(), project_tools_selected=project)
    registry = ToolRegistry()

    def rebase(path: str) -> str:
        _, root, app, method = path.split("/")
        return f"/{root}/{app}_a1b2/{method}"

    built = ToolsetBuilder(
        _Tools(), name="tools", description="Tools", path_prefix="/tools", rebase=rebase if scoped else None,
    ).tools
    for each in built:
        registry.register_tool(each)
        context.tool_state.setdefault(TOOLSET_TOOLS_BY_PATH, {})[each.path] = ApprovalTarget(
            source="toolset", instance_id=_INSTANCE, tool_name=each.path.rsplit("/", 1)[-1], owner="Tools",
            kind=kind, tool=each, defaults=defaults,  # type: ignore[arg-type]
        )
    policy = ToolRulesPolicy(
        lambda _call, _effect: "allow", context, registry, grants=grants, destination=lambda _call, _effect: _PLACE,
    )
    await policy.refresh()
    return policy


def _call(name: str, **arguments: Any) -> tuple[ToolCall, ToolEffect]:  # noqa: ANN401
    return ToolCall(id="c", name=name, arguments=arguments), classify_tool_effect(name, _WRITE)


@pytest.mark.parametrize("app", ["mariadb", "redshift"])
@pytest.mark.parametrize(("sql", "decided"), [
    ("SELECT 1", "allow"), ("DELETE FROM t", "ask"), ("DROP TABLE t", "ask"), ("SELECT 1; DELETE FROM t", "ask"),
])
async def test_a_sql_call_is_decided_by_its_statement(app: str, sql: str, decided: str) -> None:
    policy = await _policy()
    assert policy(*_call(f"{app}__execute_query", query=sql)) == decided


@pytest.mark.parametrize(("request_name", "decided"), [("insertText", "allow"), ("deleteContentRange", "ask")])
async def test_a_docs_batch_is_decided_by_its_requests(request_name: str, decided: str) -> None:
    policy = await _policy()
    assert policy(*_call("docs__batch_update_document", requests=[{request_name: {}}])) == decided


async def test_one_of_several_instances_of_a_toolset_is_decided_the_same() -> None:
    policy = await _policy(scoped=True)
    assert policy(*_call("mariadb_a1b2__execute_query", query="SELECT 1")) == "allow"
    assert policy(*_call("mariadb_a1b2__execute_query", query="DELETE FROM t")) == "ask"


async def test_a_name_the_executor_repairs_is_decided_as_the_tool_it_runs() -> None:
    policy = await _policy()
    assert policy(*_call("mariadb__execute_query" * 2, query="DELETE FROM t")) == "ask"
    assert policy(*_call("mariadb", query="DELETE FROM t")) == "ask"


async def test_arguments_that_could_not_be_parsed_ask_nobody() -> None:
    policy = await _policy()
    call = ToolCall(id="c", name="mariadb__execute_query", arguments={MALFORMED_TOOL_CALL_ARGS_KEY: '{"query": "DEL'})
    assert policy(call, classify_tool_effect(call.name, _WRITE)) == "allow"


async def test_a_conversation_grant_does_not_answer_a_call_that_deletes() -> None:
    call, effect = _call("mariadb__execute_query", query="DELETE FROM t")
    policy = await _policy(grants=ConversationGrants([(effect.tool_id, _PLACE.key, "private")]))
    assert policy(call, effect) == "ask"
    assert policy.grant_answers(call, effect) is False
    reason = policy.ask_reason(call, effect)
    assert reason is not None
    assert (reason["rule"], reason["layer"], reason["conversationGrant"]) == ("writes", "deployment", False)


async def test_an_api_action_starts_like_an_mcp_tool() -> None:
    call, effect = _call("shop__change_order", order="1")
    policy = await _policy(defaults="mcp", grants=ConversationGrants())
    assert policy(call, effect) == "ask"
    assert policy.grant_answers(call, effect) is True
    granted = await _policy(defaults="mcp", grants=ConversationGrants([(effect.tool_id, _PLACE.key, "private")]))
    assert granted(call, effect) == "allow"


@pytest.mark.parametrize(("project", "decided"), [(False, "deny"), (True, "ask")])
async def test_an_api_action_that_deletes_is_refused_unless_a_project_enabled_it(project: bool, decided: str) -> None:
    call, effect = _call("shop__change_order", order="1")
    policy = await _policy(defaults="mcp", kind="destructive", project=project)
    assert policy(call, effect) == decided
    if decided == "deny":
        rule, text = policy.denial(call, effect)
        assert rule == "tool_rules" and "can delete data" in text


@pytest.mark.parametrize(("saved", "decided"), [("allow", "allow"), ("block", "deny")])
async def test_a_rule_saved_mid_run_decides_the_next_call(saved: str, decided: str) -> None:
    store = _Store()
    policy = await _policy(store=store)
    call, effect = _call("mariadb__execute_query", query="DELETE FROM t")
    assert policy(call, effect) == "ask"
    store.values[get_toolset_tool_rules_path(_INSTANCE)] = {"tools": {"execute_query": saved}}
    await policy.refresh()
    assert policy(call, effect) == decided
    assert policy.lifts_default(call, effect) is (saved == "allow")
