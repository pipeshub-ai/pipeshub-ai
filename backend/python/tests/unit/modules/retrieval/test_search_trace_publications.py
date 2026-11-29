"""The search trace over the two paths that admit hits by another rule than the creator's own access check: an agent
searching for a caller (the caller's check narrows what the creator was granted) and hits a publication admits.

Uses the publication world of ``test_publication_scope`` (real publications over an in-memory directory)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import search_trace
from harness_core.knowledge.publications import Audience
from tests.unit.modules.retrieval.test_publication_scope import KB_RECORDS, World, world  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _isolated():  # noqa: ANN202
    mod._user_cache.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        yield
    mod._user_cache.clear()


async def test_the_callers_denials_are_not_in_granted(world: World) -> None:  # noqa: F811
    world.own["creator"] = {"v-shared": "r-shared", "v-secret": "r-secret", **KB_RECORDS}
    # a record the caller's cached enumeration still lists but the access check denies (revoked, or a RESTRICTED page)
    world.own["bob"] = {"v-shared": "r-shared", "v-secret": "r-secret", "v-bob-only": "r-bob-only"}
    await world.publish(Audience(user_ids=frozenset({"alice"})))
    inner = world._check

    async def check(user_key, org_id, **kw):  # noqa: ANN202
        out = await inner(user_key, org_id, **kw)
        if user_key != "bob":
            return out
        return type(out)(
            node_ids=out.node_ids - {"r-secret"}, node_ids_in_scope=out.node_ids_in_scope - {"r-secret"},
            records_by_vrid={v: r for v, r in out.records_by_vrid.items() if v != "v-secret"},
        )

    world.graph.check_access = AsyncMock(side_effect=check)

    with search_trace.recording() as trace:
        _, returned, _ = await world.search("creator", caller_user_id="bob")

    call = trace.last
    assert call is not None and set(returned) == {"v-shared"}
    assert "v-secret" in call.asked and "v-secret" not in call.granted, "the creator could read it, the caller could not"
    assert call.granted == set(returned) == {"v-shared"}
    assert [c.via for c in call.checks] == ["check", "caller"]
    assert all(c.form == "node" for c in call.checks)
    assert call.checks[1].nodes >= {"r-shared"} and call.checks[1].form == "node"


async def test_hits_a_publication_admits_are_noted_as_such(world: World) -> None:  # noqa: F811
    world.own["alice"] = {"v-own": "r-own"}
    await world.publish(Audience(user_ids=frozenset({"alice"})))

    with search_trace.recording() as trace:
        _, returned, _ = await world.search("alice")

    call = trace.last
    assert set(returned) == {"v-own", *KB_RECORDS}
    published = [c for c in call.checks if c.via == "publication"]
    assert len(published) == 1 and published[0].granted == set(KB_RECORDS)
    assert set(returned) <= call.granted


async def test_an_unresolvable_callers_check_is_recorded_as_all_denied(world: World) -> None:  # noqa: F811
    """No graph user for the caller: ``_within_caller_access`` returns nothing, and the trace says the caller was denied all."""
    world.own["creator"] = {"v-secret": "r-secret"}
    world.graph.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_: {"_key": user_id} if user_id == "creator" else None)

    with search_trace.recording() as trace:
        _, returned, _ = await world.search("creator", caller_user_id="bob")

    assert returned == {} and trace.last.granted == frozenset()


async def test_a_failed_caller_check_is_unavailable(world: World) -> None:  # noqa: F811
    world.own["creator"] = {"v-shared": "r-shared"}
    world.own["bob"] = {"v-shared": "r-shared"}
    inner = world._check

    async def check(user_key, org_id, **kw):  # noqa: ANN202
        if user_key == "bob":
            raise PermissionVerificationUnavailableError("graph down")
        return await inner(user_key, org_id, **kw)

    world.graph.check_access = AsyncMock(side_effect=check)
    with search_trace.recording() as trace:
        await world.search("creator", caller_user_id="bob")

    call = trace.last
    assert call.unavailable and [c.via for c in call.checks if c.unavailable] == ["caller"]
    assert call.checks[-1].form == "node" and call.granted <= {"v-shared"}
