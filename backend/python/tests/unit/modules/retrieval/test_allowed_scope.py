"""The scope a search computes before it queries the index (``allowed_scope``): its key, its single flight per tool
call, which searches share it, that it carries every value the search reads, and that only the search notes it."""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import textwrap
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.retrieval import degraded_notice, search_trace
from app.modules.retrieval.allowed_scope import (
    Scope,
    ScopeFlights,
    frozen_scope,
    scope_key,
)
from app.modules.retrieval.retrieval_service import RetrievalService

pytestmark = pytest.mark.asyncio


def _key(**over: Any) -> str:  # noqa: ANN401
    base: dict[str, Any] = {
        "org_id": "o1", "user_id": "u1", "caller_user_id": None, "people_self_user_id": "u1",
        "filter_groups": {"apps": ["a", "b"], "people": [{"roles": ["author", "editor"], "ids": ["p1"]}]},
        "time_range": {"source_created_after_ms": 1}, "virtual_record_ids": None,
    }
    return scope_key(**{**base, **over})


def test_key_sorts_dedups_and_drops_empty() -> None:
    same = _key(filter_groups={
        "apps": ["b", "a", "a"], "kb": [], "records": None,
        "people": [{"ids": ["p1"], "roles": ["editor", "author", "author"], "emails": []}],
    })
    assert same == _key()
    assert _key(filter_groups={"apps": ["a"], "people": [{"roles": ["author", "editor"], "ids": ["p1"]}]}) != _key()
    # an empty people list asks for the record-level scope, so it never keys like no people
    assert _key(filter_groups={"people": []}) != _key(filter_groups={})
    assert _key(time_range={}) == _key(time_range=None)
    assert _key(virtual_record_ids=["v2", "v1", "v1"]) == _key(virtual_record_ids=["v1", "v2"])


def test_key_includes_caller_and_narrowed_vrids() -> None:
    assert _key(caller_user_id="boss") != _key()
    assert _key(people_self_user_id="u2") != _key()
    assert _key(user_id="u2") != _key()
    assert _key(org_id="o2") != _key()
    assert _key(virtual_record_ids=["v1"]) != _key()
    assert _key(time_range={"source_created_after_ms": 2}) != _key()


async def test_waiter_cancel_does_not_cancel_computation() -> None:
    flights = ScopeFlights()
    gate = asyncio.Event()
    runs = 0

    async def compute() -> Scope:
        nonlocal runs
        runs += 1
        await gate.wait()
        return frozen_scope(accessible={"v": "r"})

    first = asyncio.ensure_future(flights.get("k", compute))
    await asyncio.sleep(0)
    search = asyncio.ensure_future(flights.get("k", compute))
    await asyncio.sleep(0)
    first.cancel()  # one waiter stopped at its budget
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    assert (await search).allowed == {"v": "r"}
    assert runs == 1


async def test_cancel_all_stops_flights_left_running() -> None:
    flights = ScopeFlights()
    started = asyncio.Event()

    async def compute() -> Scope:
        started.set()
        await asyncio.sleep(3600)
        return frozen_scope()

    waiter = asyncio.ensure_future(flights.get("k", compute))
    await started.wait()
    waiter.cancel()
    await flights.cancel_all()
    task = flights._flights["k"]
    assert task.cancelled()


def _service() -> RetrievalService:
    registry = MagicMock()
    registry.strategy_name = "single"
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        return RetrievalService(logging.getLogger("scope-test"), MagicMock(), registry, MagicMock(), MagicMock(), MagicMock())


async def test_flights_used_only_under_record_level() -> None:
    service = _service()
    computed: list[dict] = []

    async def allowed_scope(user_id: str, org_id: str, groups: dict, **_kw: Any) -> Scope:  # noqa: ANN401
        computed.append(groups)
        return frozen_scope(accessible={"v": "r"})

    service.allowed_scope = allowed_scope  # type: ignore[method-assign]
    args: dict[str, Any] = {"virtual_record_ids_from_tool": None, "time_range": None, "caller_user_id": None, "people_self_user_id": None}
    flights = ScopeFlights()
    for _ in range(2):
        await service.scope_for("u1", "o1", {"apps": ["a"]}, flights, **args)
    assert len(flights) == 0 and len(computed) == 2  # unfiltered: inline, every time
    for _ in range(2):
        await service.scope_for("u1", "o1", {"apps": ["a"], "people": [{"roles": ["author"], "ids": ["p"]}]}, flights, **args)
        await service.scope_for("u1", "o1", {"apps": ["a"], "people": []}, flights, **args)
    assert len(flights) == 2 and len(computed) == 4  # one flight per filter key
    # a new tool call has flights of its own: nothing is reused across calls
    await service.scope_for("u1", "o1", {"apps": ["a"], "people": []}, ScopeFlights(), **args)
    assert len(computed) == 5


def _names(tree: ast.AST, ctx: type) -> set[str]:
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ctx)}


def test_scope_carries_every_field_the_search_reads() -> None:
    """Every value the scope computation sets that the rest of the search reads is handed over through ``Scope``."""
    scope_src = ast.parse(textwrap.dedent(inspect.getsource(RetrievalService.allowed_scope.__wrapped__)))
    # The search body runs once per narrowing chunk (``search_with_filters`` only drives the chunks).
    search_src = ast.parse(textwrap.dedent(inspect.getsource(RetrievalService._search_with_filters_once)))
    set_by_scope = _names(scope_src, ast.Store)
    params = {a.arg for a in ast.walk(search_src) if isinstance(a, ast.arg)}
    read_by_search = _names(search_src, ast.Load)
    from_scope = {
        t.id
        for node in ast.walk(search_src) if isinstance(node, ast.Assign)
        for target in node.targets
        for t in ([target] if isinstance(target, ast.Name) else getattr(target, "elts", []))
        if isinstance(t, ast.Name) and "scope." in ast.unparse(node.value)
    }
    # Names each side uses for its own locals, never passed across.
    # ``scope_request`` is rebuilt from the same ``filter_groups`` for the edition's narrowing, not handed over.
    own_locals = {
        "exc", "response", "notices", "resolved", "early_response", "message", "status", "scope", "key", "scope_request",
    }
    needed = (set_by_scope & read_by_search) - params - own_locals
    assert len(needed) >= 12, sorted(needed)  # the check sees the hand-over at all
    missing = needed - from_scope
    assert not missing, f"the search reads {sorted(missing)} that the scope sets but does not hand over"
    # the tool's narrowed record ids come back too
    assert "virtual_record_ids_from_tool" in from_scope
    # and each one it reads from the scope is a field of Scope
    fields = set(Scope.__dataclass_fields__)
    for node in ast.walk(search_src):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "scope":
            assert node.attr in fields, node.attr
    # the fields the design names are all there
    assert {
        "filters", "selection", "scopes", "containers", "use_containers", "accessible", "user", "published_via",
        "notice_apps", "record_level", "entity_filtered", "people_filtered", "narrowed_tool_vrids",
        "early",
    } <= fields


async def test_trace_and_notices_emitted_by_the_search_only() -> None:
    """The scope computation notes no route and no notice; the search notes the route once, and an early answer's
    notices once, even when its scope came from a shared flight."""
    service = _service()
    notice = [{"app": "a", "kind": "syncing"}]
    early = frozen_scope(early={"status": "accessible_records_not_found", "message": "none"},
                         early_notices=notice, trace_path=("record_id", False))

    async def allowed_scope(*_a: Any, **_kw: Any) -> Scope:  # noqa: ANN401
        search_trace.note_path("never")  # what a computation might note: hidden from the trace
        return early

    service.allowed_scope = search_trace.isolated_call(allowed_scope)  # type: ignore[method-assign]
    flights = ScopeFlights()
    groups = {"people": []}
    with search_trace.recording() as trace, degraded_notice.tracking() if hasattr(degraded_notice, "tracking") else _null():
        # another search computes first (shares the flight), then this search reads it
        await service.scope_for("u1", "o1", groups, flights, virtual_record_ids_from_tool=None, time_range=None,
                                caller_user_id=None, people_self_user_id=None)
        response = await service.search_with_filters(["q"], "u1", "o1", filter_groups=groups, scope_flights=flights)
    assert response["status"] == "accessible_records_not_found"
    paths = [c.path for c in trace.calls]
    assert paths == ["record_id"], paths


class _null:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_a: object) -> None:
        return None


async def test_early_notices_are_noted_by_the_search() -> None:
    service = _service()
    notice = {"app": "a", "kind": "syncing"}
    early = frozen_scope(early={"status": "accessible_records_not_found", "accessNotices": [notice]},
                         early_notices=[notice], trace_path=("record_id", False))
    service.allowed_scope = AsyncMock(return_value=early)  # type: ignore[method-assign]
    with patch.object(degraded_notice, "note_access") as note:
        await service.search_with_filters(["q"], "u1", "o1", filter_groups={})
    note.assert_called_once_with([notice])


def test_a_shared_scope_cannot_be_changed_by_one_reader() -> None:
    scope = frozen_scope(accessible={"v1": "r1"}, filters={"apps": ["a"]})
    with pytest.raises(TypeError):
        scope.accessible["v2"] = "r2"  # type: ignore[index]
