"""Review probes for the ``people`` argument in on-behalf runs, kept as regression tests (R1-2, R1-4).

A service-account agent reads knowledge as its own identity ("creator-id"); the person chatting is bob, the token user
and the caller. The search bounds what it returns by bob too, so the people lookup must: a person known only through a
record bob cannot read is never shown. "me" is bob, never the agent identity.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import entity_filters
from app.agents.actions.knowledge_graph.ops.people_args import (
    author_ids_for,
    resolve_people_args,
)
from app.modules.retrieval.allowed_scope import Scope
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.turn_filters import token_user_id_of

pytestmark = pytest.mark.asyncio

PRIYA = {"id": "u-a", "fullName": "Priya Raman", "email": "priya@x.io"}
SECRET = {"id": "u-b", "fullName": "Priya Secret", "email": "psecret@x.io"}
# Who reads which record, and which node authored it.
READS = {"creator-id": {"r-a", "r-b"}, "bob-id": {"r-a"}}
AUTHOR_OF = {"r-a": "u-a", "r-b": "u-b"}


def _ctx(user_id: str) -> EntityAccessContext:
    return EntityAccessContext(
        org_id="org-1", user_key=f"key-of-{user_id}", app_level_app_ids=frozenset(),
        record_level_app_ids=frozenset({"jira-1"}), record_group_ids=frozenset(), app_names={"jira-1": "Jira"},
    )


class _Retrieval:
    """``allowed_scope`` as the search computes it: the reader's records, narrowed to the caller's when one is set."""

    def __init__(self, records: set[str]) -> None:
        self.records = records
        self.allowed_scope = AsyncMock(side_effect=self._scope)

    async def _scope(self, user_id: str, org_id: str, groups: dict, *, caller_user_id: str | None, **_: Any) -> Scope:  # noqa: ANN401
        assert org_id == "org-1" and groups["people"] == []
        readable = READS[user_id] & (READS[caller_user_id] if caller_user_id else READS[user_id]) & self.records
        return Scope(checked={f"v-{r}": r for r in sorted(readable)})

    async def _within_caller_access(self, permitted: dict, caller: str, org_id: str, *, record_exact: bool) -> dict:
        """The caller's own check on each cited record (the people search's bound with publications off)."""
        assert org_id == "org-1" and record_exact
        return {v: r for v, r in permitted.items() if r in READS[caller]}


def _state(users: list[dict], records: set[str]) -> dict[str, Any]:
    async def linked(_org: str, fragment: str, *, record_ids: list[str], **_: object) -> list[dict]:
        """The store's join: users that authored one of ``record_ids`` (the reader-checked map) and match the text."""
        authors = {AUTHOR_OF[r] for r in record_ids}
        return [{**u, "collection": "users"} for u in users if u["id"] in authors and fragment in u["fullName"].lower()]

    graph = MagicMock()
    graph.find_people_linked_to_records = AsyncMock(side_effect=linked)
    # "me": the token user's own nodes, by id and email.
    graph.find_users = AsyncMock(return_value=[])
    graph.find_people = AsyncMock(return_value=[])
    return {
        "org_id": "org-1", "user_id": "bob-id", "knowledge_user_id": "creator-id", "user_email": "bob@x.io",
        "user_info": {"userId": "bob-id", "orgId": "org-1", "callerUserId": "bob-id"}, "graph_provider": graph,
        "retrieval_service": _Retrieval(records),
    }


@pytest.fixture(autouse=True)
def _seams(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ctx(*_: Any, **kw: Any) -> EntityAccessContext:  # noqa: ANN401
        return _ctx(kw["user_id"])

    monkeypatch.setattr(entity_filters, "get_entity_access_context", ctx)


async def test_probe_people_lookup_is_bounded_by_the_caller() -> None:
    """R1-2: the agent identity can read a record of each Priya, bob only Priya Raman's. The answer names no one and
    searches for Priya Raman, as in the same world with every record bob's bounded search cannot read deleted."""
    state = _state([PRIYA, SECRET], {"r-a", "r-b"})
    out = await resolve_people_args(state, [{"person": "Priya", "roles": ["author"]}])
    assert out.reply is None and out.clauses == [{"roles": ["author"], "ids": ["u-a"]}]
    scope_call = state["retrieval_service"].allowed_scope.await_args
    assert scope_call.args[0] == "creator-id"
    assert scope_call.kwargs["caller_user_id"] == "bob-id" and scope_call.kwargs["people_self_user_id"] == "bob-id"
    deleted = _state([PRIYA], {"r-a"})
    assert out == await resolve_people_args(deleted, [{"person": "Priya", "roles": ["author"]}])


async def test_probe_navigate_me_is_the_token_user() -> None:
    """R1-4: navigate's "me" is bob's graph node, as the search's ``self`` is the token user."""
    state = _state([], set())
    graph = state["graph_provider"]
    graph.get_user_by_user_id = AsyncMock(
        side_effect=lambda uid, **_: {"_key": f"key-of-{uid}", "orgId": "org-1", "email": "bob@x.io"},
    )
    graph.find_users = AsyncMock(return_value=[])
    out = await author_ids_for(state, [{"person": "me", "roles": ["author"]}], ("author",))
    ids = out.clauses[0]["ids"]
    assert token_user_id_of(state) == "bob-id"
    assert ids == ["key-of-bob-id"] and "key-of-creator-id" not in ids
    assert graph.get_user_by_user_id.await_args.args[0] == "bob-id"
