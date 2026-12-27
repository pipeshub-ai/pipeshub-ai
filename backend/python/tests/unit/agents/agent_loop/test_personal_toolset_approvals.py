"""Approvals for a personal toolset instance, one a user added for themselves: its rules are the
person's own, as an MCP server's are. Its card offers "Don't ask again", which saves the answer
as its rule once the instance is confirmed to be theirs; the model is told the user can change
it. An org instance's rules stay the admin's."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.events.base import EventType
from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
from app.agent_loop_lib.hooks.middleware.decisions import PreDecision
from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents import toolset_store
from app.agents.agent_loop import tool_approvals as approvals
from app.agents.agent_loop.instance_creator import ToolInstanceCreator
from app.agents.agent_loop.tool_approvals import ToolApprovalAnswer
from app.agents.agent_loop.tool_loader import _record_for_approvals
from app.agents.constants.toolset_constants import (
    get_toolset_config_path,
    get_toolset_personal_owner_path,
    get_toolset_user_instance_path,
)
from app.api.routes.agent import _resolve_toolset_configs
from app.modules.agents.readiness import _toolset_readiness
from tests.unit.agents.agent_loop.test_tool_approvals import (
    _context,
    _Store,
    run_request,
)
from tests.unit.agents.agent_loop.test_toolset_tool_approvals import (
    _DONE,
    _FILE_IT,
    _INSTANCE,
    _Jira,
    _stopped_turn,
)

_OWN = {"_id": "inst-j", "scope": "personal", "orgId": "org-1", "createdBy": "user-1"}
_OWN_RECORD = {get_toolset_user_instance_path("org-1", "user-1", "inst-j"): _OWN}


def _tools(context: Any, *, personal: bool = True) -> dict[str, Any]:  # noqa: ANN401
    tools = {t.name: t for t in ToolsetBuilder(_Jira(), name="jira", description="Jira", path_prefix="/tools/jira").tools}
    for t in tools.values():
        _record_for_approvals(context, t, _INSTANCE, fallback_owner="jira", personal=personal)
    return tools


async def _ask(store: _Store) -> dict[str, Any]:
    context = _context(store)
    asked = await run_request(context, list(_tools(context).values()), _FILE_IT, _DONE)
    (blocked,) = asked.events.of(EventType.TOOL_BLOCKED)
    return blocked["approval"]


async def _answer(store: _Store, approval_id: str, decision: str, *, owned: bool) -> None:
    answer = ToolApprovalAnswer(approval_id=approval_id, decision=decision, remember=True)  # type: ignore[arg-type]
    context = _context(store, tool_approval=answer)
    with patch.object(toolset_store, "get_personal_instance", new=AsyncMock(return_value=_OWN if owned else None)):
        await run_request(
            context, list(_tools(context).values()), _DONE, history=_stopped_turn(), query=f"Tool approval: {decision}",
        )


def _saved_rules(store: _Store) -> dict[str, Any]:
    return (store.values.get("/services/toolset-tool-rules/inst-j") or {}).get("tools", {})


@pytest.fixture(autouse=True)
def _nothing_created() -> None:
    _Jira.created = []


class TestItsCard:
    async def test_offers_dont_ask_again(self) -> None:
        assert (await _ask(_Store()))["canRemember"] is True

    async def test_an_org_instances_card_still_doesnt(self) -> None:
        store = _Store()
        context = _context(store)
        asked = await run_request(context, list(_tools(context, personal=False).values()), _FILE_IT, _DONE)
        (blocked,) = asked.events.of(EventType.TOOL_BLOCKED)
        assert blocked["approval"]["canRemember"] is False

    async def test_a_denied_tool_is_the_users_to_allow_not_an_admins(self) -> None:
        store = _Store()
        store.values |= {**_OWN_RECORD, "/services/toolset-tool-rules/inst-j": {"tools": {"delete_issue": "block"}}}
        context = _context(store)
        ctx = ToolCallContext(tool_path=_tools(context)["jira__delete_issue"].path, tool_input={"key": "J-1"})
        await approvals.approval_gate(context)(ctx, AsyncMock())
        assert ctx.decision == PreDecision.DENY
        reason = ctx.decision_reason or ""
        assert "the user's tool approval rules" in reason and "admin" not in reason


class TestDontAskAgain:
    @pytest.mark.parametrize("decision,rule", [("allow", "allow"), ("deny", "block")])
    async def test_saves_the_owners_rule(self, decision: str, rule: str) -> None:
        store = _Store()
        approval = await _ask(store)
        await _answer(store, approval["approvalId"], decision, owned=True)
        assert _saved_rules(store) == {"delete_issue": rule}

    async def test_saves_nothing_unless_the_instance_is_the_persons_own(self) -> None:
        store = _Store()
        approval = await _ask(store)
        await _answer(store, approval["approvalId"], "allow", owned=False)
        assert _saved_rules(store) == {}

    async def test_the_user_hears_that_a_block_was_not_saved(self) -> None:
        store = _Store()
        approval = await _ask(store)
        with patch.object(approvals, "_remember", new=AsyncMock(return_value="failed")):
            await _answer(store, approval["approvalId"], "deny", owned=True)
        assert "couldn't be saved" in str(store.values)


class TestTheLoaderKnowsWhichAreOwn:
    def test_from_the_mark_the_server_put_on_the_sign_in(self) -> None:
        context = MagicMock(toolset_configs={"inst-j": {"scope": "personal"}, "inst-o": {"isAuthenticated": True}})
        creator = ToolInstanceCreator(context)
        assert (creator.instance_is_personal("inst-j"), creator.instance_is_personal("inst-o"), creator.instance_is_personal("x")) == (
            True, False, False,
        )


_JIRA = [{"instanceId": "inst-j", "name": "jira"}]
_SIGN_IN = get_toolset_config_path("inst-j", "user-1")
_OWNER = get_toolset_personal_owner_path("inst-j")


async def _by_a_chat(config: Any, bound: frozenset[str]) -> dict[str, Any]:  # noqa: ANN401
    _, configs, *_ = await _toolset_readiness(
        _JIRA, config_service=config, credential_owner="user-1", agent_owned=False, prefetched_auth=None, bound=bound,
    )
    return configs


async def _by_a_run(config: Any, bound: frozenset[str]) -> dict[str, Any]:  # noqa: ANN401
    configs, *_ = await _resolve_toolset_configs(
        config, _JIRA, credential_lookup_id="user-1", executing_user_id="user-1", prefetched={}, agent_id="assistant",
        is_service_account=False, logger=logging.getLogger(__name__), bound=bound,
    )
    return configs


@pytest.mark.parametrize("load", [_by_a_chat, _by_a_run])
class TestABlockReachesTheChat:
    """From the stored sign-in to the gate, in an edition without organization rules: there a toolset's rules
    count only where the instance is known to be the person's own."""

    async def _decision(self, load: Any, monkeypatch: pytest.MonkeyPatch, records: dict[str, Any], *, held: bool = False,  # noqa: ANN401
                        own: dict[str, Any] = _OWN_RECORD, tool: str = "create_issue", rule: str = "block") -> PreDecision:
        monkeypatch.setattr("app.edition_config.organization_toolset_tool_rules", False, raising=False)

        async def get_config(path: str, *_: object, **__: object) -> Any:  # noqa: ANN401
            if isinstance(records.get(path), Exception):
                raise records[path]
            return records.get(path)

        configs = await load(MagicMock(get_config=get_config), frozenset({"inst-j"} if held else ()))
        store = _Store()
        store.values |= {**own, "/services/toolset-tool-rules/inst-j": {"tools": {tool: rule}}}
        context = _context(store)
        personal = ToolInstanceCreator(MagicMock(toolset_configs=configs)).instance_is_personal("inst-j")
        ctx = ToolCallContext(tool_path=_tools(context, personal=personal)[f"jira__{tool}"].path, tool_input={})
        await approvals.approval_gate(context)(ctx, AsyncMock())
        return ctx.decision

    async def test_from_the_mark_on_the_sign_in(self, load: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        records = {_SIGN_IN: {"isAuthenticated": True, "scope": "personal"}}
        assert await self._decision(load, monkeypatch, records) == PreDecision.DENY

    async def test_when_the_turn_holds_the_credential_and_no_sign_in_is_read(self, load: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        assert await self._decision(load, monkeypatch, {_OWNER: {"orgId": "org-1", "userId": "user-1"}}, held=True) == PreDecision.DENY
        assert await self._decision(load, monkeypatch, {_OWNER: ConnectionError("down")}, held=True) == PreDecision.DENY

    async def test_not_for_an_org_instance(self, load: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        assert await self._decision(load, monkeypatch, {_SIGN_IN: {"isAuthenticated": True}}) == PreDecision.ALLOW
        assert await self._decision(load, monkeypatch, {}, held=True) == PreDecision.ALLOW

    async def test_an_org_instance_whose_owner_cannot_be_read_gets_no_stored_allow(self, load: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        unread, allow = {_OWNER: ConnectionError("down")}, {"tool": "delete_issue", "rule": "allow"}
        assert await self._decision(load, monkeypatch, unread, held=True, **allow) == PreDecision.ALLOW
        assert await self._decision(load, monkeypatch, unread, held=True, own={}, **allow) == PreDecision.ASK
