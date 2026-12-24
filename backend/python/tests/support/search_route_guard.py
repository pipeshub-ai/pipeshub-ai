"""An integration test whose store would serve the container filter must say which search route it means.

Search keeps the record-scoped path unless ``SEARCH_CONTAINER_FILTER`` is on, read once at import. A test written for the container
route that never turns the switch on still passes, on the other route, and stops testing what it names; and the shapes such a world
takes (a planner built in a helper, the membership flag set through a constant, served containers mocked, a search through the HTTP
route) are too many to read from the source. So this watches the scope resolver itself while integration tests run: when a test that
requests neither ``container_filter_on`` nor ``container_filter_off`` runs a search whose store serves containers, in its body or in a
fixture's setup or teardown, the test fails.

With the switch off the resolver never asks the store, so for an undeclared test the guard reads it once more, with the same
arguments, after the search has its answer. A test double is read without being called (its return value, or its side-effect
function), so the test's own call counts and side-effect items are untouched; a double whose answer is a list or an exception is not
read. A test also declares a route by setting the module constant in its body (``monkeypatch.setattr(..., "SEARCH_CONTAINER_FILTER",
...)`` or a scoped patch), as the static check accepts; that declaration holds for its fixtures' teardown too. A search in another
process is not seen. Registered by ``tests/conftest.py`` (``pytest_plugins``); tested by
``tests/unit/test_search_route_guard.py``.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator

DECLARING_FIXTURES = frozenset({"container_filter_on", "container_filter_off"})
SWITCH = "SEARCH_CONTAINER_FILTER"
# ``declared`` and ``start`` belong to the test, not to a phase: a declaration in the body also covers the teardown after it.
_state: dict[str, Any] = {"watching": False, "served": False, "declared": False, "start": None}


def _resolve_args(args: tuple, kwargs: dict) -> tuple[Any, Any, Any, Any] | None:
    names = ("user_id", "org_id", "filters", "time_range")
    values = list(args[:4]) + [kwargs.get(n) for n in names[len(args[:4]):]]
    if kwargs.get("prefer_record_ids") or kwargs.get("record_level"):
        return None  # the record-id route whatever the switch: nothing to declare
    return tuple(values)  # type: ignore[return-value]


async def _containers(graph: Any, asked: tuple) -> Any:  # noqa: ANN401
    """What the store would answer, read so the test cannot tell: a test double is not called."""
    read = graph.get_accessible_containers
    if not isinstance(read, mock.NonCallableMock):
        return await read(*asked)
    effect = read.side_effect
    if effect is None:
        return read.return_value
    if callable(effect) and not (isinstance(effect, type) and issubclass(effect, BaseException)):
        value = effect(*asked)
        return await value if inspect.isawaitable(value) else value
    return None  # a list of answers or an exception: reading it would use an item the test counts on


def _switch_setattrs(item: pytest.Item) -> int:
    records = getattr(getattr(item, "funcargs", {}).get("monkeypatch"), "_setattr", ())
    return sum(1 for target, name, _value in records if name == SWITCH and getattr(target, "__name__", "").endswith("retrieval_service"))


def install() -> None:
    import app.modules.retrieval.retrieval_service as retrieval_service

    original = retrieval_service.RetrievalService._resolve_search_scope
    if getattr(original, "_search_route_guard", False):
        return

    async def watched(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = await original(self, *args, **kwargs)
        if not _state["watching"] or _state["served"]:
            return result
        if _state["start"] is not None and getattr(retrieval_service, SWITCH) != _state["start"]:
            _state["declared"] = True  # the body set the switch itself (a scoped patch, or an assignment)
        if result[0] is not None:  # the container route, taken without a declaration (the switch set some other way)
            _state["served"] = True
            return result
        asked = _resolve_args(args, kwargs)
        if asked is not None and not retrieval_service.SEARCH_CONTAINER_FILTER:
            try:
                containers = await _containers(self.graph_provider, asked)
            except Exception:  # a store that cannot answer serves nothing
                return result
            if getattr(containers, "fallback_reason", "unknown") is None:
                _state["served"] = True
        return result

    watched._search_route_guard = True  # type: ignore[attr-defined]
    retrieval_service.RetrievalService._resolve_search_scope = watched


def _watch_phase(item: pytest.Item, phase: str) -> Generator[None, Any, None]:
    watching = item.get_closest_marker("integration") is not None and not DECLARING_FIXTURES.intersection(item.fixturenames)
    if watching:
        install()  # on the first watched test, so a run without integration tests never imports retrieval for it
    if phase == "setup":
        _state.update(declared=False, start=None)
    if phase == "call" and watching:
        import app.modules.retrieval.retrieval_service as retrieval_service

        _state["start"] = getattr(retrieval_service, SWITCH)  # after every fixture, the autouse default included
    before = _switch_setattrs(item) if phase == "call" else 0
    _state.update(watching=watching, served=False)
    outcome = yield
    if phase == "call" and _switch_setattrs(item) > before:
        _state["declared"] = True  # the body set the module constant: a declaration, as the static check accepts
    served = _state["served"] and not _state["declared"]
    _state.update(watching=False, served=False)
    if phase == "teardown":
        _state.update(declared=False, start=None)
    if served and outcome.excinfo is None:
        outcome.force_exception(pytest.fail.Exception(
            "a search in this test or its fixtures ran where the store serves the container filter, but the test requests "
            "neither container_filter_on (the container route) nor container_filter_off (the record-id route, the shipped default)",
            pytrace=False,
        ))


# Every phase: a fixture that searches during setup or teardown is as undeclared as the test body.
@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Any, None]:
    yield from _watch_phase(item, "setup")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, None]:
    yield from _watch_phase(item, "call")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, Any, None]:
    yield from _watch_phase(item, "teardown")
