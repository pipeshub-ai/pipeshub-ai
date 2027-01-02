"""A write asks, naming its connection, when it could go to another one than the person expects.

The real tool loader and approval gate run; the store and the client factory are faked.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
from app.agent_loop_lib.hooks.middleware.decisions import PreDecision
from app.agents.agent_loop import tool_approvals as approvals
from app.agents.agent_loop.connection_guard import CHILD_RUN
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.instance_creator import ToolInstanceCreator
from app.agents.agent_loop.tool_approvals import ToolApprovalAnswer, ToolRules
from app.agents.agent_loop.tool_loader import PipesHubToolLoader
from tests.support.config_service import FakeConfigurationService
from tests.unit.agents.agent_loop.test_toolset_tool_approvals import (  # noqa: F401
    _Jira,
    _jira_factory,
)

A, B = "inst-a", "inst-b"
NAMES = {A: "Acme Jira", B: "Beta Jira"}
INSTANCES = "/services/toolset-instances"


def _sign_in(store: FakeConfigurationService, instance: str, *, lapsed: bool = False) -> None:
    store.put(f"/services/toolsets/{instance}/user-1", {"isAuthenticated": not lapsed})


def _store(*signed_in: str) -> FakeConfigurationService:
    store = FakeConfigurationService()
    store.put(INSTANCES, [{"_id": i, "orgId": "org-1", "toolsetType": "jira"} for i in (A, B)])
    for instance in signed_in:
        _sign_in(store, instance)
    return store


async def _load(store: Any, instance: str, *, conversation: str = "conv-1", watched: bool = True, firing: bool = False, helper: bool = False) -> tuple[AgentContext, Any]:  # noqa: ANN401
    context = AgentContext(
        org_id="org-1", user_id="user-1", user_email="u@example.com", logger=MagicMock(),
        retrieval_service=MagicMock(config_service=store), config_service=store,
        client_name=approvals.WEB_CLIENT_NAME if watched else "slack", chat_streaming=True,
        conversation_id=conversation, schedule_firing_id="fire" if firing else None,
        agent_toolsets=[{"name": "jira", "instanceId": instance, "instanceName": NAMES[instance]}],
        toolset_configs={instance: {"auth": {}}},
    )
    if helper:
        context.tool_state[CHILD_RUN] = True
    catalogue = MagicMock()
    catalogue.get_all_toolsets.return_value = {"jira": {"class": _Jira, "isInternal": False, "description": "Jira"}}
    with patch("app.agents.registry.toolset_registry.get_toolset_registry", return_value=catalogue):
        registry = await PipesHubToolLoader().load(context)
    return context, registry


async def _call(context: AgentContext, registry: Any, tool: str = "create_issue") -> ToolCallContext:  # noqa: ANN401
    path = registry.path_for_name(f"jira__{tool}")
    ctx = ToolCallContext(tool_path=path, tool_input={"title": "t"} if tool == "create_issue" else {"jql": "x"})

    async def _next() -> None:
        return None

    await approvals.approval_gate(context)(ctx, _next)
    return ctx


def _asked(ctx: ToolCallContext) -> dict[str, Any] | None:
    return ctx.pending_approval.details if ctx.pending_approval is not None else None


async def _write_runs_unasked(store: Any, instance: str, **load: Any) -> bool:  # noqa: ANN401
    context, registry = await _load(store, instance, **load)
    ctx = await _call(context, registry)
    return ctx.pending_approval is None and ctx.decision != PreDecision.DENY


@pytest.mark.usefixtures("_jira_factory")
class TestWhichConnection:
    async def test_the_only_connection_writes_as_before(self) -> None:
        assert await _write_runs_unasked(_store(A), A)

    @pytest.mark.parametrize("lapsed", [False, True])
    async def test_another_connections_sign_in_record_makes_a_write_ask_and_name_its_own(self, lapsed: bool) -> None:
        store = _store(A)
        _sign_in(store, B, lapsed=lapsed)
        context, registry = await _load(store, A)
        card = _asked(await _call(context, registry))
        assert card is not None
        assert (card["serverName"], card["instanceId"], card["canRemember"]) == ("Acme Jira", A, False)

    async def test_ones_own_connections_card_offers_no_saved_answer_when_it_names_the_connection(self) -> None:
        with patch.object(ToolInstanceCreator, "instance_is_personal", return_value=True):
            context, registry = await _load(_store(A, B), A)
        card = _asked(await _call(context, registry))
        assert card is not None and (card["instanceId"], card["canRemember"]) == (A, False)

    async def test_a_personal_connection_beside_the_organizations_counts(self) -> None:
        store = _store(A)
        store.put(INSTANCES, [{"_id": A, "orgId": "org-1", "toolsetType": "jira"}])
        own = {"_id": "mine", "orgId": "org-1", "toolsetType": "jira", "scope": "personal", "createdBy": "user-1"}
        with patch("app.agents.toolset_store.load_user_instances", return_value=[own]):
            _sign_in(store, "mine")
            context, registry = await _load(store, A)
        assert _asked(await _call(context, registry)) is not None

    async def test_a_read_never_asks(self) -> None:
        context, registry = await _load(_store(A, B), A)
        assert (await _call(context, registry, "search_issues")).pending_approval is None

    async def test_after_the_first_sign_in_is_gone_a_write_to_the_other_asks(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        context, registry = await _load(store, B)
        card = _asked(await _call(context, registry))
        assert card is not None and card["serverName"] == "Beta Jira"

    async def test_in_a_new_conversation_too(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        assert not await _write_runs_unasked(store, B, conversation="conv-2")

    async def test_a_read_does_not_make_the_other_connection_the_known_one(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        context, registry = await _load(store, B)
        assert (await _call(context, registry, "search_issues")).pending_approval is None
        assert not await _write_runs_unasked(store, B)

    async def test_once_an_approved_write_ran_there_it_is_the_known_one(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        context, registry = await _load(store, B)
        context.tool_state[approvals.KERNEL_ASKS] = True  # the call a person approved, as the executor runs it
        assert (await _call(context, registry)).pending_approval is None
        assert await _write_runs_unasked(store, B)

    async def test_an_allow_saved_for_the_tool_does_not_answer_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.edition_config.organization_toolset_tool_rules", True, raising=False)
        store = _store(A, B)
        await approvals.save_instance_rules(store, ToolRules(tools={"create_issue": "allow"}), instance_id=A)  # type: ignore[arg-type]
        assert not await _write_runs_unasked(store, A)

    async def test_where_nobody_can_see_a_card_it_is_refused_with_a_sentence(self) -> None:
        context, registry = await _load(_store(A, B), A, watched=False)
        ctx = await _call(context, registry)
        assert (ctx.decision, ctx.decision_code) == (PreDecision.DENY, "connection_unseen")
        assert "“Acme Jira” connection" in str(ctx.decision_reason)

    async def test_a_store_that_cannot_say_makes_it_ask(self) -> None:
        store = _store(A)

        async def _down(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            raise RuntimeError("down")

        with patch("app.api.routes.toolsets._load_toolset_instances", _down):
            assert not await _write_runs_unasked(store, A)


@pytest.mark.usefixtures("_jira_factory")
class TestSchedulesAndRecords:
    async def test_a_schedule_is_not_moved_by_what_the_person_approved_in_a_chat(self) -> None:
        store = _store(A)
        firing = {"conversation": "fire-1", "firing": True}
        assert await _write_runs_unasked(store, A, **firing)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        context, registry = await _load(store, B)
        context.tool_state[approvals.KERNEL_ASKS] = True
        assert (await _call(context, registry)).pending_approval is None  # approved and run in a chat
        assert not await _write_runs_unasked(store, B, conversation="fire-2", firing=True)

    async def test_a_record_still_in_use_is_written_again(self) -> None:
        store = _store(A)
        path = "/services/agents/connections-used/org-1/owner-user-1/jira"
        store.put(path, {"instanceId": A, "at": 0})
        context, registry = await _load(store, A)
        await _call(context, registry)
        assert (await store.get_config(path))["at"] > 0

    async def test_a_record_the_store_does_not_take_is_logged_and_the_call_goes_on(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        store = _store(A)

        async def _refused(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
            return False

        store.set_config = _refused  # type: ignore[method-assign]
        assert await _write_runs_unasked(store, A)
        assert "connection_guard.unsaved" in caplog.text

    async def test_a_call_with_no_approval_hook_still_notes_the_connection(self) -> None:
        store = _store(A)
        context, registry = await _load(store, A)
        tool = registry.resolve_by_name("jira__create_issue")
        await tool.execute(title="t")
        assert await store.get_config("/services/agents/connections-used/org-1/owner-user-1/jira") is not None


@pytest.mark.usefixtures("_jira_factory")
class TestHelpersAndLateAnswers:
    async def test_a_helper_of_a_scheduled_run_asks_when_the_schedules_wrote_elsewhere(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A, conversation="fire-1", firing=True)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        context, registry = await _load(store, B, conversation="chat")
        context.tool_state[approvals.KERNEL_ASKS] = True
        await _call(context, registry)  # approved in a chat
        context, registry = await _load(store, B, conversation="helper", helper=True)
        assert _asked(await _call(context, registry)) is not None

    async def test_a_helpers_write_does_not_move_where_the_schedules_write(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A, conversation="fire-1", firing=True)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        context, registry = await _load(store, B, conversation="helper", helper=True)
        context.tool_state[approvals.KERNEL_ASKS] = True
        await _call(context, registry)
        assert not await _write_runs_unasked(store, B, conversation="fire-2", firing=True)

    async def test_an_approval_for_a_answered_after_a_ended_runs_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(A, B)
        context, registry = await _load(store, A)
        card = _asked(await _call(context, registry))
        assert card is not None and card["instanceId"] == A
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        context, registry = await _load(store, B)
        context.previous_conversations = [{"role": "bot_response", "_ref": "row"}]
        ran = AsyncMock()
        monkeypatch.setattr(approvals, "_run", ran)
        monkeypatch.setattr(approvals, "_show", AsyncMock())
        claim = store.create_config_if_absent  # the stand-in takes no ttl
        store.create_config_if_absent = lambda key, value, **_: claim(key, value)  # type: ignore[method-assign]
        settled = await approvals._settle(
            context, MagicMock(), ToolApprovalAnswer(approval_id=card["approvalId"], decision="allow", card_row_id="row"),
        )
        ran.assert_not_called()
        assert "no longer available" in settled.result


@pytest.mark.usefixtures("_jira_factory")
class TestAScheduleThatWritesThroughHelpers:
    async def test_it_asks_before_b_after_the_person_approved_b_in_a_chat(self) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A, conversation="firing-1", helper=True)
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        context, registry = await _load(store, B, conversation="chat")
        context.tool_state[approvals.KERNEL_ASKS] = True
        await _call(context, registry)
        assert not await _write_runs_unasked(store, B, conversation="firing-2", helper=True)
