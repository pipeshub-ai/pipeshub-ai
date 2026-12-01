"""A caller that knows the asking organisation adds ``user_lookup_scope(org_id)`` to its user lookup.

The default adds that organisation, so each lookup below finds the person's user in it: a person in two
organisations has a user in each with the same user id, and the other organisation's is stored first here.
The edition's own binding is whatever ``app.edition_config.user_lookup_scope`` returns.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.agents.agent_loop.skills.manager_factory import run_user_key
from app.api.routes.chatbot import readable_for_reader
from app.modules.agents.service.builders import _resolve_service_account_binding
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.chat_helpers import accessible_node_names
from app.utils.user_lookup import user_lookup_scope

ORG = "org-1"
OTHER = "org-2"
PERSON = {"_key": "key-1", "id": "key-1", "userId": "user-1", "orgId": ORG}
PERSON_THERE = {"_key": "key-1b", "id": "key-1b", "userId": "user-1", "orgId": OTHER}
SERVICE_ACCOUNT = {
    "_key": "key-sa", "id": "key-sa", "userId": "sa-1", "orgId": ORG, "kind": "service", "isActive": True,
}


class _Graph:
    """A store holding each user under its organisation. With no organisation a lookup returns the first stored."""

    def __init__(self, *users: dict[str, Any]) -> None:
        self.users = list(users)
        self.lookups: list[tuple[str, dict[str, Any]]] = []

    async def get_user_by_user_id(
        self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None,
    ) -> dict[str, Any] | None:
        self.lookups.append((user_id, {"raise_on_error": raise_on_error, "org_id": org_id}))
        for user in self.users:
            if user["userId"] == user_id and (org_id is None or user["orgId"] == org_id):
                return dict(user)
        return None

    async def check_access(self, user_key: str, org_id: str, *, node_ids: set[str], **_: object) -> AccessCheck:
        allowed = frozenset(node_ids) if user_key in {PERSON["_key"], SERVICE_ACCOUNT["_key"]} else frozenset()
        return AccessCheck(node_ids=allowed, names={n: f"name of {n}" for n in allowed})

    async def get_knowledge_hub_access_v3(self, user_key: str, org_id: str, **_: object) -> object:
        return object()


@pytest.fixture
def default_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lookups run with the default binding, whichever one this build installs."""
    monkeypatch.setattr("app.edition_config.user_lookup_scope", user_lookup_scope)


def test_the_default_adds_the_asking_organisation() -> None:
    assert user_lookup_scope(ORG) == {"org_id": ORG}


@pytest.mark.parametrize("org_id", [None, ""])
def test_with_no_organisation_it_adds_nothing(org_id: str | None) -> None:
    assert user_lookup_scope(org_id) == {}


@pytest.mark.usefixtures("default_scope")
class TestEachLookupFindsThePersonInTheAskingOrganisation:
    async def test_the_names_a_person_may_open(self) -> None:
        graph = _Graph(PERSON_THERE, PERSON)
        assert await accessible_node_names(graph, {"r1"}, "user-1", ORG) == {"r1": "name of r1"}
        assert graph.lookups == [("user-1", {"raise_on_error": True, "org_id": ORG})]

    async def test_the_reader_check(self) -> None:
        graph = _Graph(PERSON_THERE, PERSON)
        assert await readable_for_reader(graph, {"r1"}, "user-1", ORG) == {"r1": "name of r1"}
        assert graph.lookups == [("user-1", {"raise_on_error": True, "org_id": ORG})]

    async def test_a_service_account_binding(self) -> None:
        graph = _Graph(SERVICE_ACCOUNT)
        assert await _resolve_service_account_binding("sa-1", graph, ORG) == "sa-1"
        assert graph.lookups == [("sa-1", {"raise_on_error": True, "org_id": ORG})]

    async def test_a_runs_user_key(self) -> None:
        graph = _Graph(PERSON_THERE, PERSON)
        context = MagicMock(user_key="", user_id="user-1", org_id=ORG, graph_provider=graph)
        assert await run_user_key(context) == "key-1"
        assert graph.lookups == [("user-1", {"raise_on_error": False, "org_id": ORG})]
