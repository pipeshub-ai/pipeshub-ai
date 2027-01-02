"""A schedule never writes through a connection its person may not use.

The lookup Node asks (`GET /instances/{id}`), the tool loader and the approval gate are the product's own."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agent_loop_lib.hooks.middleware.decisions import PreDecision
from app.agents.agent_loop.connection_guard import _normalized
from app.agents.agent_loop.instance_creator import ToolInstanceCreator
from app.agents.run_definition import signed_in_first
from app.agents.tools.factories.registry import ClientFactoryRegistry
from app.api.routes import toolsets
from tests.support.config_service import FakeConfigurationService
from tests.unit.agents.agent_loop.test_connection_guard import (  # noqa: F401
    INSTANCES,
    A,
    B,
    _approved,
    _call,
    _firing,
    _jira_factory,
    _load,
    _Schedule,
    _store,
)

PERSONAL = "/services/toolset-user-instances"


def _personal(store: FakeConfigurationService, org: str, owner: str, instance: str) -> None:
    store.put(f"{PERSONAL}/{org}/{owner}/{instance}", {
        "_id": instance, "orgId": org, "toolsetType": "jira", "authType": "API_TOKEN", "scope": "personal",
        "createdBy": owner, "instanceName": "Private",
    })


@pytest.fixture
def world() -> FakeConfigurationService:
    store = FakeConfigurationService()
    store.put(INSTANCES, [
        {"_id": "org-jira", "orgId": "org-1", "toolsetType": "jira", "authType": "API_TOKEN"},
        {"_id": "org2-in-list", "orgId": "org-2", "toolsetType": "jira", "authType": "API_TOKEN"},
    ])
    _personal(store, "org-1", "alice", "alices")
    _personal(store, "org-1", "bob", "bobs")
    _personal(store, "org-2", "alice", "alices-in-org-2")
    # A record that lies under Alice's path but is Bob's.
    store.put(f"{PERSONAL}/org-1/alice/misfiled", {
        "_id": "misfiled", "orgId": "org-1", "toolsetType": "jira", "scope": "personal", "createdBy": "bob"})
    return store


async def _ask(store: Any, user: str, instance: str, *, admin: bool = False) -> tuple[int, object]:  # noqa: ANN401
    request = MagicMock()
    request.app.state.toolset_registry.get_toolset_metadata.return_value = None
    with patch.object(toolsets, "_get_user_context", return_value={"user_id": user, "org_id": "org-1"}), \
         patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=admin)):
        try:
            answer = await toolsets.get_toolset_instance(instance, request, config_service=store)
        except HTTPException as refused:
            return refused.status_code, refused.detail
    return 200, answer["instance"]["toolsetType"]


@pytest.mark.parametrize("admin", [False, True])
async def test_the_lookup_says_yes_to_the_orgs_and_ones_own_and_one_and_the_same_no_to_the_rest(world: Any, admin: bool) -> None:  # noqa: ANN401
    for mine in ("org-jira", "alices"):
        assert await _ask(world, "alice", mine, admin=admin) == (200, "jira")
    refusals = {
        repr(await _ask(world, "alice", other, admin=admin))
        for other in ("bobs", "alices-in-org-2", "org2-in-list", "misfiled", "never-was", "bob", "constructor")
    }
    assert len(refusals) == 1, refusals
    assert refusals.pop().startswith("(404")


def test_every_app_a_run_guards_is_named_as_its_connections_type_is() -> None:
    """Node compares the two exactly; one that differed would be refused for its own owner."""
    from app.agents.registry.toolset_registry import get_toolset_registry

    registry = get_toolset_registry()
    registry.auto_discover_toolsets()
    seen = 0
    for name in registry._toolsets:
        meta = registry.get_toolset_metadata(name) or {}
        if meta.get("isInternal") or ClientFactoryRegistry.get_factory(name) is None:
            continue
        seen += 1
        guarded = _normalized(name)
        assert re.fullmatch(r"[a-z0-9-]{1,64}", guarded), guarded
        # What an instance stores: the type as sent, lower-cased, and accepted by the registry.
        for sent in (str(meta["name"]), name, str(meta["name"]).replace(" ", "_")):
            stored = sent.lower()
            assert registry.get_toolset_metadata(stored) is not None
            assert re.sub(r"[ _]", "", stored.lower()) == guarded, (name, sent)
    assert seen > 15, seen


@pytest.mark.usefixtures("_jira_factory")
class TestAForeignConnectionOnTheSchedule:
    """Should one be stored all the same (an older row, the right lost since): it opens nothing."""

    @pytest.mark.parametrize("foreign", ["bobs", "never-was", B])
    async def test_neither_loop_loads_it_and_no_write_runs(self, foreign: str) -> None:
        store = _store(A)
        listed: list[object] = [{"name": "jira", "instanceId": A}]
        assert await signed_in_first(listed, store, "user-1", {foreign}) == listed
        context, registry = await _load(store, A, firing=_firing({"jira": foreign}))
        found = ToolInstanceCreator(context).binding_for_app("jira")
        assert found is not None and found["instanceId"] == A
        assert (await _call(context, registry)).decision == PreDecision.DENY
        for load in ({"firing": _firing({"jira": foreign})}, {"schedule": _Schedule({"jira": foreign})}):
            ctx = await _approved(store, A, **load)
            assert (ctx.decision, ctx.decision_code) == (PreDecision.DENY, "connection_changed")

    async def test_listed_first_but_not_signed_in_it_is_not_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("INSTANCE_TOOL_IDS", raising=False)
        store = _store(A)
        listed: list[object] = [{"name": "jira", "instanceId": B}, {"name": "jira", "instanceId": A}]
        first = (await signed_in_first(listed, store, "user-1", {B}))[0]
        assert isinstance(first, dict) and first["instanceId"] == A
        context, _ = await _load(store, A, firing=_firing({"jira": B}))
        context.agent_toolsets = listed  # type: ignore[assignment]
        found = ToolInstanceCreator(context).binding_for_app("jira")
        assert found is not None and found["instanceId"] == A

    async def test_a_service_agents_run_uses_the_agents_sign_in_never_the_persons(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The person is signed in to B, the agent to A: a schedule that holds B gets A loaded and writes nothing."""
        monkeypatch.delenv("INSTANCE_TOOL_IDS", raising=False)
        store = _store(B)
        store.put(f"/services/toolsets/{A}/agent-1", {"isAuthenticated": True})
        listed: list[object] = [{"name": "jira", "instanceId": B}, {"name": "jira", "instanceId": A}]
        first = (await signed_in_first(listed, store, "agent-1", {B}))[0]
        assert isinstance(first, dict) and first["instanceId"] == A
        ctx = await _approved(store, A, schedule=_Schedule({"jira": B}))
        assert ctx.decision_code == "connection_changed"
