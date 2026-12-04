"""How a people-filtered search answers what the record-filter engine says (``RetrievalService._engine_scope``).

The engine's own rules are in ``test_record_filter_engine.py``; here: too broad, timed out and an outage each give their
one answer and never a part; the engine is the only path under people (never the enumeration), with indexes building
too (the engine walks the reader's readable set itself), and on a caller's behalf bounded by the caller's own copies; a
chat or agent search (no route deadline) still stops at the engine's own deadline.
"""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval import retrieval_service as rs
from app.modules.retrieval.record_filter import budget
from app.modules.retrieval.record_filter.engine import (
    Deadline,
    RecordFilterTimedOut,
    RecordFilterTooBroad,
)
from app.modules.retrieval.retrieval_service import RetrievalService
from app.utils.request_deadline import seconds_left

ORG = "o1"
PEOPLE = {"people": [{"roles": ["author"], "ids": ["u-priya"]}]}


def _service(*, ready: bool = True) -> RetrievalService:
    graph = MagicMock()
    graph.record_filter_indexes_ready = AsyncMock(return_value=ready)
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        s = RetrievalService(logging.getLogger("engine-scope"), MagicMock(), MagicMock(), MagicMock(), graph, MagicMock())
    s._publication_scope = AsyncMock(return_value=None)  # type: ignore[method-assign]
    s._excluded_demo_apps = AsyncMock(return_value=frozenset())  # type: ignore[method-assign]
    s._get_user_cached = AsyncMock(return_value={"_key": "k-mei"})  # type: ignore[method-assign]
    s._notice_app_ids = AsyncMock(return_value=[])  # type: ignore[method-assign]
    s._notice_apps = AsyncMock(return_value=[])  # type: ignore[method-assign]
    s._resolve_search_scope = AsyncMock(side_effect=AssertionError("the enumeration must not run"))  # type: ignore[method-assign]
    return s


class _Engine:
    """Stands in for ``Engine``: answers ``outcome`` (a map, or an exception to raise)."""

    outcome: Any = None
    built = 0

    def __init__(self, *_a: Any, **_k: Any) -> None:  # noqa: ANN401
        type(self).built += 1

    async def run(self) -> dict[str, str]:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return dict(self.outcome or {})


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> type[_Engine]:
    _Engine.outcome, _Engine.built = None, 0
    monkeypatch.setattr(rs, "Engine", _Engine)
    monkeypatch.setattr(rs, "engine_input", AsyncMock(return_value=object()))
    refs = [{"userIds": ["u-priya"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}]
    monkeypatch.setattr(rs, "resolve_people_refs", AsyncMock(return_value=refs))
    return _Engine


@pytest.mark.parametrize(("raised", "status", "message"), [
    (RecordFilterTooBroad(), Status.INVALID_FILTER, rs.TOO_BROAD_MESSAGE),
    (RecordFilterTimedOut(), Status.SEARCH_TIMED_OUT, rs.SEARCH_TIMED_OUT_MESSAGE),
    (RuntimeError("store down"), Status.PERMISSION_CHECK_UNAVAILABLE, rs.PERMISSION_CHECK_UNAVAILABLE_MESSAGE),
], ids=["too_broad", "timed_out", "outage"])
async def test_each_engine_outcome_is_one_answer_never_a_part(
    engine: type[_Engine], raised: BaseException, status: Status, message: str,
) -> None:
    engine.outcome = raised
    scope = await _service().allowed_scope("u-mei", ORG, dict(PEOPLE))
    assert engine.built == 1
    assert scope.early is not None and scope.checked is None
    assert scope.early["status"] == status.value and scope.early["message"] == message
    assert not scope.early.get("searchResults")


async def test_a_reader_without_a_graph_user_is_unavailable_not_empty(engine: type[_Engine]) -> None:
    s = _service()
    s._get_user_cached = AsyncMock(return_value=None)  # type: ignore[method-assign]
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE))
    assert engine.built == 0
    assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value


@pytest.mark.parametrize("ready", [True, False], ids=["indexes_ready", "indexes_building"])
async def test_the_engine_is_the_only_path_under_people(
    engine: type[_Engine], monkeypatch: pytest.MonkeyPatch, ready: bool,
) -> None:
    """No switch and no index state sends a people search to the enumeration: building indexes only tell the engine
    to walk the reader's readable set itself."""
    monkeypatch.setenv("RECORD_FILTER_ENGINE", "0")      # a leftover setting changes nothing
    engine.outcome = {"v1": "r1"}
    s = _service(ready=ready)
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE))
    assert engine.built == 1
    assert scope.checked == {"v1": "r1"}
    s._resolve_search_scope.assert_not_called()
    assert rs.engine_input.await_args.kwargs["indexes_ready"] is ready
    assert rs.engine_input.await_args.kwargs["caller_copies"] is None


async def test_a_search_on_a_callers_behalf_is_bounded_by_the_callers_own_copies(engine: type[_Engine]) -> None:
    s = _service()
    caller_own = rs._RecordCopies({"v1": ("r1", "r2"), "v2": ("r9",)})
    s._publication_scope = AsyncMock(return_value=rs._PublicationScope({}, caller_own))  # type: ignore[method-assign]
    engine.outcome = {"v1": "r1"}
    s._get_user_cached = AsyncMock(side_effect=lambda uid, _org: {"_key": f"k-{uid}"})  # type: ignore[method-assign]
    await s.allowed_scope("u-mei", ORG, dict(PEOPLE), caller_user_id="u-caller")
    assert rs.engine_input.await_args.kwargs["caller_copies"] == frozenset({"r1", "r2", "r9"})
    # and every copy must pass the caller's own access check, as their graph user
    assert rs.engine_input.await_args.kwargs["caller_key"] == "k-u-caller"


@pytest.mark.parametrize("caller", [None, "u-mei"], ids=["no_caller", "caller_is_the_reader"])
async def test_without_another_caller_no_caller_check_is_asked(engine: type[_Engine], caller: str | None) -> None:
    s = _service()
    engine.outcome = {"v1": "r1"}
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE), caller_user_id=caller)
    assert rs.engine_input.await_args.kwargs["caller_key"] is None
    assert scope.caller_checked is False


async def test_on_a_callers_behalf_with_publications_off_the_caller_still_bounds_the_people_search(
    engine: type[_Engine],
) -> None:
    """Unreadable-records property: a service-account agent answering a caller, publications off (the default). Each copy must pass the
    caller's own access check in the engine, and each hit again when it is cited."""
    s = _service()
    s._get_user_cached = AsyncMock(side_effect=lambda uid, _org: {"_key": f"k-{uid}"})  # type: ignore[method-assign]
    engine.outcome = {"v1": "r1"}
    scope = await s.allowed_scope("u-agent", ORG, dict(PEOPLE), caller_user_id="u-caller")
    assert rs.engine_input.await_args.kwargs["caller_copies"] is None     # no publication scope: no enumeration
    assert rs.engine_input.await_args.kwargs["caller_key"] == "k-u-caller"
    assert scope.caller_checked is True


async def test_under_people_the_entity_filter_reads_only_the_readable_matches(engine: type[_Engine], monkeypatch: pytest.MonkeyPatch) -> None:
    """no org-wide entity lookup first: the one lookup is within the engine's readable matches, inside the org
    binding; ``record_exact`` keeps a hit only through the record that decides its vrid."""
    calls: list[dict[str, Any]] = []

    class Resolver:
        def __init__(self, _graph: Any) -> None:  # noqa: ANN401
            pass

        async def match(self, org_id: str, raw: Any, *, within: list[str] | None = None) -> Any:  # noqa: ANN401
            from app.core import org_context

            calls.append({"within": within, "bound": org_context.bound_org_id()})
            hit = MagicMock(virtual_record_id="v1", record_id="r1")
            other = MagicMock(virtual_record_id="v2", record_id="r-other-copy")
            return MagicMock(error=None, constrained=True, hits=[hit, other])

    monkeypatch.setattr(rs, "EntityFilterResolver", Resolver)
    engine.outcome = {"v1": "r1", "v2": "r2"}
    scope = await _service().allowed_scope("u-mei", ORG, {**PEOPLE, "entityFilters": {"entityIds": ["e1"]}})
    assert calls == [{"within": ["r1", "r2"], "bound": ORG}]
    assert dict(scope.checked or {}) == {"v1": "r1"}


async def test_under_people_a_failed_entity_lookup_is_the_people_filters_unavailable_answer(
    engine: type[_Engine], monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Resolver:
        def __init__(self, _graph: Any) -> None:  # noqa: ANN401
            pass

        async def match(self, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            raise rs.EntityFilterUnavailableError()

    monkeypatch.setattr(rs, "EntityFilterResolver", Resolver)
    engine.outcome = {"v1": "r1"}
    scope = await _service().allowed_scope("u-mei", ORG, {**PEOPLE, "entityFilters": {"entityIds": ["e1"]}})
    assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    assert scope.early["message"] == rs.PERMISSION_CHECK_UNAVAILABLE_MESSAGE


@pytest.mark.parametrize(("caller", "want"), [(None, ""), (RuntimeError("down"), "unavailable")], ids=["no_graph_user", "outage"])
async def test_a_caller_with_no_graph_user_reads_nothing_and_an_unreadable_one_is_unavailable(
    engine: type[_Engine], caller: Any, want: str,  # noqa: ANN401
) -> None:
    s = _service()
    s._publication_scope = AsyncMock(return_value=rs._PublicationScope({}, rs._RecordCopies({"v1": ("r1",)})))  # type: ignore[method-assign]

    async def get_user(uid: str, _org: str) -> dict | None:
        if uid != "u-caller":
            return {"_key": "k-mei"}
        if isinstance(caller, BaseException):
            raise caller
        return caller

    s._get_user_cached = AsyncMock(side_effect=get_user)  # type: ignore[method-assign]
    engine.outcome = {"v1": "r1"}
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE), caller_user_id="u-caller")
    if want == "unavailable":
        assert engine.built == 0
        assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    else:
        assert rs.engine_input.await_args.kwargs["caller_key"] == ""


@pytest.mark.parametrize(("caller_own", "want"), [({}, frozenset()), ({"v1": "r1"}, None)], ids=["caller_unresolved", "no_copies"])
async def test_a_caller_bound_that_admits_nothing_or_cannot_bound_by_record_fails_closed(
    engine: type[_Engine], caller_own: dict, want: frozenset | None,
) -> None:
    s = _service()
    s._publication_scope = AsyncMock(return_value=rs._PublicationScope({}, caller_own))  # type: ignore[method-assign]
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE), caller_user_id="u-caller")
    if want is None:      # a map without copies: unavailable, never an unbounded search
        assert engine.built == 0
        assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
    else:
        assert rs.engine_input.await_args.kwargs["caller_copies"] == want


async def test_an_unreadable_caller_bound_is_unavailable(engine: type[_Engine]) -> None:
    s = _service()
    s._publication_scope = AsyncMock(side_effect=PermissionVerificationUnavailableError())  # type: ignore[method-assign]
    scope = await s.allowed_scope("u-mei", ORG, dict(PEOPLE), caller_user_id="u-caller")
    assert engine.built == 0
    assert scope.early is not None and scope.early["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value


def test_a_search_without_a_route_deadline_still_stops_at_the_engines_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat and agent searches set no request deadline (``request_deadline``); the engine's clock still ends them."""
    from app.modules.retrieval.record_filter import engine as engine_mod

    assert seconds_left() is None
    monkeypatch.setattr(budget, "default_deadline_seconds", lambda: 10.0)
    now = [1000.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    clock = Deadline()
    now[0] += 9.9
    clock.check()
    now[0] += 0.2
    with pytest.raises(RecordFilterTimedOut):
        clock.check()
