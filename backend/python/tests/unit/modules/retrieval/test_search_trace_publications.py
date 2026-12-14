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


async def test_an_unresolvable_caller_is_recorded_as_a_denial_no_check_was_sent_for(world: World) -> None:  # noqa: F811
    """No graph user for the caller: ``_within_caller_access`` sends no check and returns nothing; the trace says the
    caller was denied all, without a check being issued."""
    world.own["creator"] = {"v-secret": "r-secret"}
    world.own["bob"] = {"v-secret": "r-secret"}     # enumerated for Bob, so the creator's hit reaches the caller gate
    world.graph.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_: {"_key": user_id} if user_id == "creator" else None)

    with search_trace.recording() as trace:
        _, returned, _ = await world.search("creator", caller_user_id="bob")

    call = trace.last
    assert returned == {} and call.granted == frozenset()
    caller = [c for c in call.checks if c.via == "caller"]
    assert len(caller) == 1 and not caller[0].issued and not caller[0].unavailable
    assert caller[0].asked == {"v-secret"} and caller[0].granted == frozenset()
    assert all(c.issued for c in call.checks if c.via != "caller")


async def test_a_failed_caller_lookup_is_unavailable_and_admits_nothing(world: World) -> None:  # noqa: F811
    world.own["creator"] = {"v-shared": "r-shared"}
    world.own["bob"] = {"v-shared": "r-shared"}

    async def user(user_id: str, **_: object) -> dict[str, str]:
        if user_id == "bob":
            raise ConnectionError("graph down")
        return {"_key": user_id, "id": user_id}

    world.graph.get_user_by_user_id = AsyncMock(side_effect=user)
    with search_trace.recording() as trace:
        _, returned, _ = await world.search("creator", caller_user_id="bob")

    call = trace.last
    assert returned == {}
    (caller,) = [c for c in call.checks if c.via == "caller"]
    assert caller.unavailable and not caller.issued and caller.asked == {"v-shared"}
    assert call.granted == frozenset(), "the creator's grant is not admitted when the caller could not be looked up"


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
        _, returned, _ = await world.search("creator", caller_user_id="bob")

    call = trace.last
    assert call.unavailable and [c.via for c in call.checks if c.unavailable] == ["caller"]
    assert call.checks[-1].form == "node" and call.checks[-1].issued
    assert returned == {} and call.granted == frozenset(), "the creator could read it; the caller's check did not run"


def _published() -> tuple[list[dict], dict[str, str], dict[str, object]]:
    hits = [{"metadata": {"virtualRecordId": v}} for v in KB_RECORDS]
    return hits, dict(KB_RECORDS), {v: object() for v in KB_RECORDS}


async def test_a_scoped_publication_records_what_it_was_asked_and_what_the_scope_kept(world: World) -> None:  # noqa: F811
    hits, enumerated, via = _published()
    inside = AsyncMock(return_value={"r-pub-1"})
    with patch("app.harness.knowledge.scope_overlay.within_scopes_by_place", inside), search_trace.recording() as trace:
        admitted = await world.service._published_hits(hits, enumerated, via, [object()], "org")

    (row,) = trace.last.checks
    assert set(admitted) == {"v-pub-1"}
    assert row.via == "publication" and row.asked == set(KB_RECORDS) and row.granted == {"v-pub-1"}
    assert trace.last.granted == {"v-pub-1"}


async def test_a_failed_scoped_publication_check_is_unavailable(world: World) -> None:  # noqa: F811
    hits, enumerated, via = _published()
    failing = AsyncMock(side_effect=PermissionVerificationUnavailableError("graph down"))
    with (
        patch("app.harness.knowledge.scope_overlay.within_scopes_by_place", failing),
        search_trace.recording() as trace,
        pytest.raises(PermissionVerificationUnavailableError),
    ):
        await world.service._published_hits(hits, enumerated, via, [object()], "org")

    (row,) = trace.last.checks
    assert row.via == "publication" and row.unavailable and row.asked == set(KB_RECORDS)
    assert trace.last.granted == frozenset()


async def test_an_unscoped_publication_grants_every_published_hit(world: World) -> None:  # noqa: F811
    hits, enumerated, via = _published()
    with search_trace.recording() as trace:
        admitted = await world.service._published_hits(hits, enumerated, via, [], "org")
    (row,) = trace.last.checks
    assert set(admitted) == row.asked == row.granted == set(KB_RECORDS)
