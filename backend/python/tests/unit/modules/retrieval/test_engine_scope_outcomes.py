"""How a people-filtered search answers what the record-filter engine says (``RetrievalService._engine_scope``).

The engine's own rules are in ``test_record_filter_engine.py``; here: too broad, timed out and an outage each give their
one answer and never a part, the engine runs only when it is switched on and the store's indexes are ready, and a chat or
agent search (no route deadline) still stops at the engine's own deadline.
"""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import retrieval_service as rs
from app.modules.retrieval.record_filter import budget
from app.modules.retrieval.record_filter.engine import RecordFilterTimedOut, RecordFilterTooBroad, _Clock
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
    monkeypatch.setenv("RECORD_FILTER_ENGINE", "on")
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


@pytest.mark.parametrize(("switch", "ready"), [("", True), ("on", False)], ids=["switched_off", "indexes_building"])
async def test_the_engine_runs_only_switched_on_and_on_ready_indexes(
    engine: type[_Engine], monkeypatch: pytest.MonkeyPatch, switch: str, ready: bool,
) -> None:
    monkeypatch.setenv("RECORD_FILTER_ENGINE", switch)
    s = _service(ready=ready)
    s._resolve_search_scope = AsyncMock(return_value=(None, {}, {"_key": "k-mei"}))  # type: ignore[method-assign]
    await s.allowed_scope("u-mei", ORG, dict(PEOPLE))
    assert engine.built == 0


def test_a_search_without_a_route_deadline_still_stops_at_the_engines_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat and agent searches set no request deadline (``request_deadline``); the engine's clock still ends them."""
    from app.modules.retrieval.record_filter import engine as engine_mod

    assert seconds_left() is None
    monkeypatch.setattr(budget, "default_deadline_seconds", lambda: 10.0)
    now = [1000.0]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: now[0])
    clock = _Clock()
    now[0] += 9.9
    clock.check()
    now[0] += 0.2
    with pytest.raises(RecordFilterTimedOut):
        clock.check()
