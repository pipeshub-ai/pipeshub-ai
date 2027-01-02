"""A write asks, naming its connection, when it could go to another one than the person expects.

The real tool loader and approval gate run; the store and the client factory are faked.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
from app.agent_loop_lib.hooks.middleware.decisions import PreDecision
from app.agents.agent_loop import tool_approvals as approvals
from app.agents.agent_loop.connection_guard import SCHEDULE_CONNECTIONS, made_with
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.instance_creator import ToolInstanceCreator
from app.agents.agent_loop.schedule_tool import SchedulesApi
from app.agents.agent_loop.tool_approvals import ToolApprovalAnswer, ToolRules
from app.agents.agent_loop.tool_loader import PipesHubToolLoader
from app.agents.run_definition import build_run_definition, signed_in_first
from app.schedules.firing import scheduled_turn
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


async def _load(store: Any, instance: str, *, conversation: str = "conv-1", watched: bool = True, schedule: Any = None, firing: dict[str, Any] | None = None) -> tuple[AgentContext, Any]:  # noqa: ANN401
    context = AgentContext(
        org_id="org-1", user_id="user-1", user_email="u@example.com", logger=MagicMock(),
        retrieval_service=MagicMock(config_service=store), config_service=store,
        client_name=approvals.WEB_CLIENT_NAME if watched else "slack", chat_streaming=True,
        conversation_id=conversation,
        agent_toolsets=[{"name": "jira", "instanceId": instance, "instanceName": NAMES[instance]}],
        toolset_configs={instance: {"auth": {}}},
    )
    if schedule is not None:
        context.tool_state[SCHEDULE_CONNECTIONS] = schedule
    if firing is not None:
        context.tool_state["schedule_firing"] = firing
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


class _Schedule:
    """One schedule's connections; ``held`` None stands for a run no schedule started."""

    def __init__(self, held: dict[str, str] | None = None) -> None:
        self.held = held

    async def read(self) -> dict[str, str] | None:
        return None if self.held is None else dict(self.held)

    async def keep(self, app: str, instance_id: str) -> str:
        assert self.held is not None
        return self.held.setdefault(app, instance_id)


async def _approved(store: Any, instance: str, **load: Any) -> ToolCallContext:  # noqa: ANN401
    """The write a person said yes to, as the executor then runs it."""
    context, registry = await _load(store, instance, **load)
    context.tool_state[approvals.KERNEL_ASKS] = True
    return await _call(context, registry)


@pytest.mark.usefixtures("_jira_factory")
class TestTheSchedulesOwnConnection:
    async def test_a_schedule_that_holds_none_asks_even_with_one_connection_and_reads_keep_nothing(self) -> None:
        store, schedule = _store(A), _Schedule({})
        context, registry = await _load(store, A, schedule=schedule)
        await _call(context, registry, "search_issues")
        assert schedule.held == {}
        card = _asked(await _call(context, registry))
        assert card is not None and card["serverName"] == "Acme Jira"
        assert schedule.held == {}

    async def test_the_allowed_write_is_kept_and_the_next_one_runs_unasked(self) -> None:
        store, schedule = _store(A, B), _Schedule({})
        await _approved(store, A, schedule=schedule)
        assert schedule.held == {"jira": A}
        assert await _write_runs_unasked(store, A, schedule=schedule, conversation="fire-2")

    async def test_an_approval_for_one_schedule_does_not_count_for_another(self) -> None:
        store, first, second = _store(A), _Schedule({}), _Schedule({})
        await _approved(store, A, schedule=first)
        assert not await _write_runs_unasked(store, A, schedule=second)

    async def test_on_another_connection_a_write_is_refused_even_after_the_person_chose_it_in_a_chat(self) -> None:
        store, schedule = _store(A), _Schedule({"jira": A})
        await store.delete_config(f"/services/toolsets/{A}/user-1")
        _sign_in(store, B)
        await _approved(store, B, conversation="chat")
        for ctx in (await _approved(store, B, schedule=schedule), await _call(*await _load(store, B, schedule=schedule))):
            assert (ctx.decision, ctx.decision_code) == (PreDecision.DENY, "connection_changed")
            assert "new schedule" in str(ctx.decision_reason)
        assert schedule.held == {"jira": A}
        context, registry = await _load(store, B, schedule=schedule)
        assert (await _call(context, registry, "search_issues")).decision != PreDecision.DENY

    async def test_a_schedules_write_moves_no_record_of_the_person(self) -> None:
        store = _store(A)
        await _approved(store, A, schedule=_Schedule({}))
        assert await store.get_config("/services/agents/connections-used/org-1/owner-user-1/jira") is None

    async def test_a_schedule_that_cannot_be_read_writes_nothing(self) -> None:
        class _Down(_Schedule):
            async def read(self) -> dict[str, str] | None:
                raise RuntimeError("down")

        ctx = await _approved(_store(A), A, schedule=_Down({}))
        assert (ctx.decision, ctx.decision_code) == (PreDecision.DENY, "connection_unread")

    async def test_a_run_no_schedule_started_compares_as_a_chat_does(self) -> None:
        assert await _write_runs_unasked(_store(A), A, schedule=_Schedule(None))
        assert not await _write_runs_unasked(_store(A, B), A, schedule=_Schedule(None))


def _firing(held: dict[str, str] | None) -> dict[str, Any]:
    return {"firingId": "f1", "askDeadline": 0.0, "scheduleId": "sch-1", "connections": held}


@pytest.fixture
def _node(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """Every call a classic turn makes to the schedules API."""
    calls: list[tuple[str, str, Any]] = []

    async def _request(self: Any, method: str, suffix: str, **sent: Any) -> dict[str, Any]:  # noqa: ANN401
        calls.append((method, suffix, sent["body"]))
        return sent["body"]

    monkeypatch.setattr(SchedulesApi, "request", _request)
    monkeypatch.setattr(AgentContext, "node_authorization", lambda self: "Bearer t")
    return calls


@pytest.mark.usefixtures("_jira_factory")
class TestAClassicScheduledTurn:
    async def test_the_turns_connections_hold_and_a_turn_keeps_none_on_the_schedule(
        self, _node: list[tuple[str, str, Any]],
    ) -> None:
        store = _store(A)
        assert await _write_runs_unasked(store, A, firing=_firing({"jira": A}))
        ctx = await _approved(store, A, firing=_firing({"jira": B}))
        assert ctx.decision_code == "connection_changed"
        allowed = await _approved(store, A, firing=_firing({}))
        assert allowed.decision != PreDecision.DENY
        assert _node == []

    def test_nothing_in_python_calls_the_route_that_keeps_a_connection(self) -> None:
        """Node keeps it, when the owner allows the card in the app; the route takes the app's session only."""
        app = Path(approvals.__file__).parents[2]
        calling = re.compile(r'"PUT",\s*f?"[^"]*/connections/')
        assert [str(p.relative_to(app)) for p in app.rglob("*.py") if calling.search(p.read_text(encoding="utf-8"))] == []

    async def test_a_turn_that_names_no_connections_writes_nothing(self) -> None:
        ctx = await _approved(_store(A), A, firing=_firing(None))
        assert ctx.decision_code == "connection_unread"

    async def test_a_card_answered_later_writes_where_node_says_the_schedule_holds(
        self, _node: list[tuple[str, str, Any]],
    ) -> None:
        store = _store(A)
        context, registry = await _load(store, A)  # the person's own request: Node kept the connection before it
        context.tool_state["held_connections"] = {"jira": A}
        context.tool_state[approvals._APPROVED_CALL] = approvals._ApprovedCall(
            registry.path_for_name("jira__create_issue"), approvals._arguments_key({"title": "t"}),
        )
        assert (await _call(context, registry)).decision != PreDecision.DENY
        assert _node == []  # no run writes the schedule

    async def test_a_card_answered_later_still_writes_when_node_kept_nothing(self) -> None:
        context, registry = await _load(_store(A), A)
        context.tool_state[approvals._APPROVED_CALL] = approvals._ApprovedCall(
            registry.path_for_name("jira__create_issue"), approvals._arguments_key({"title": "t"}),
        )
        assert (await _call(context, registry)).decision != PreDecision.DENY


@pytest.mark.parametrize(
    ("sent", "held"), [('{"jira": "inst-a"}', {"jira": A}), ("{}", {}), ("[1]", None), ("nonsense", None), (None, None)],
)
def test_the_scheduled_turns_marks_carry_the_schedule_and_its_connections(sent: str | None, held: object) -> None:
    headers = {"x-pipeshub-schedule-firing": "f1", "x-pipeshub-ask-deadline": "2030-01-01T00:00:00Z",
               "x-pipeshub-schedule-id": "sch-1"}
    if sent is not None:
        headers["x-pipeshub-schedule-connections"] = sent
    marks = scheduled_turn(headers)
    assert marks is not None
    assert (marks["scheduleId"], marks["connections"]) == ("sch-1", held)


@pytest.mark.usefixtures("_jira_factory")
class TestTheHeldConnectionAfterAnotherSignIn:
    async def test_the_definition_names_the_connection_the_schedule_holds_while_it_is_signed_in(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("INSTANCE_TOOL_IDS", raising=False)
        listed: list[object] = [{"name": "jira", "instanceId": i} for i in (A, B)]

        async def named(*signed_in: str) -> str | None:
            ordered = await signed_in_first(listed, _store(*signed_in), "user-1", {B})
            built = build_run_definition(
                {"toolsets": ordered}, agent_key="agentIdPlaceholder", actions_enabled=True, mcp_enabled=False,
                web_search_provider=None,
            )
            return built.toolsets[0].instance_id

        assert await named(A, B) == B
        assert await named(A) == A  # the held one is signed out: what can be used, whose writes are then refused

    async def test_a_fired_classic_turn_loads_the_connection_its_schedule_holds(self) -> None:
        context, _ = await _load(_store(A, B), A, firing=_firing({"jira": B}))
        context.agent_toolsets = [{"name": "jira", "instanceId": i} for i in (A, B)]
        context.toolset_configs.update({i: {"auth": {}} for i in (A, B)})
        found = ToolInstanceCreator(context).binding_for_app("jira")
        assert found is not None and found["instanceId"] == B

    async def test_a_second_card_for_another_connection_does_not_write_once_the_schedule_holds_one(self) -> None:
        context, registry = await _load(_store(A, B), B)
        context.tool_state["held_connections"] = {"jira": A}
        context.tool_state[approvals._APPROVED_CALL] = approvals._ApprovedCall(
            registry.path_for_name("jira__create_issue"), approvals._arguments_key({"title": "t"}),
        )
        ctx = await _call(context, registry)
        assert (ctx.decision, ctx.decision_code) == (PreDecision.DENY, "connection_changed")
        assert await context.config_service.get_config("/services/agents/connections-used/org-1/owner-user-1/jira") is None


@pytest.mark.usefixtures("_jira_factory")
class TestWhatAScheduleIsMadeWith:
    async def test_the_only_connection_is_handed_to_it(self) -> None:
        context, _ = await _load(_store(A), A)
        assert made_with(context) == {"jira": A}

    async def test_one_the_chat_would_ask_about_is_not(self) -> None:
        context, _ = await _load(_store(A, B), A)
        assert made_with(context) == {}
