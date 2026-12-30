"""How searches, chat and agent turns, sync runs and connector removals end is announced, failures included.

Each announcement carries ids, kinds, outcomes, counts and durations only, never a query or an answer,
and costs nothing while no listener is subscribed.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import platform_events
from app.agent_loop_lib.core.types import AgentResult, Goal
from app.agent_loop_lib.events.base import EventType
from app.agents.agent_loop.turn_log import AgentRunTiming, log_turn_end
from app.api.routes.search import _announce_search_end
from app.connectors.core.sync import run_context
from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator
from app.connectors.core.sync.sync_runner import run_sync_task
from app.core import org_context
from app.utils.request_context import reset_context, set_context
from app.utils.stage_timer import RunTimer

if TYPE_CHECKING:
    from collections.abc import Iterator

_LOG = logging.getLogger("tests.end_announcements")
_USER = {"orgId": "o1", "userId": "u1", "email": "ada@example.com"}


@pytest.fixture(autouse=True)
def _restore_listeners() -> Iterator[None]:
    # These tests reset the bus; the plug-ins' subscriptions in this process come back after each one.
    saved = dict(platform_events._listeners)
    yield
    platform_events.reset()
    platform_events._listeners.update(saved)


@pytest.fixture
def heard() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    platform_events.reset()
    platform_events.on("*", lambda name, payload: events.append((name, dict(payload))))
    token = set_context("req-1")
    with org_context.bind(org_context.OrgContext("o1", "u1", "user", "jwt", "req-1")):
        yield events
    reset_context(token)
    platform_events.reset()


class TestSearchEnd:
    def test_a_search_that_returned_results(self, heard: list) -> None:
        _announce_search_end(_USER, "search", 0.0, status_code=200, count=3)
        (name, p), = heard
        assert name == "search.completed"
        assert p | {"duration_seconds": None} == {
            "org_id": "o1", "user_id": "u1", "email_domain": "example.com", "search_type": "search",
            "outcome": "success", "duration_seconds": None, "error_class": None, "count": 3, "request_id": "req-1",
        }
        assert p["duration_seconds"] > 0

    def test_nothing_found_is_no_failure(self, heard: list) -> None:
        _announce_search_end(_USER, "search", 0.0, status_code=404)
        assert heard[0][1]["outcome"] == "success" and heard[0][1]["error_class"] is None

    @pytest.mark.parametrize(("status", "error_class"), [(500, "internal"), (503, "unavailable"), (400, "bad_request")])
    def test_a_failed_status_says_its_class(self, heard: list, status: int, error_class: str) -> None:
        _announce_search_end(_USER, "retrieve", 0.0, status_code=status, count=7)
        p = heard[0][1]
        assert (p["outcome"], p["error_class"], p["count"]) == ("failure", error_class, 0)

    @pytest.mark.parametrize(("exc", "error_class"), [
        (TimeoutError(), "timeout"), (asyncio.CancelledError(), "cancelled"), (KeyError("x"), "internal"),
    ])
    def test_a_raised_error_says_its_class(self, heard: list, exc: BaseException, error_class: str) -> None:
        _announce_search_end(_USER, "timeline", 0.0, exc=exc)
        assert (heard[0][1]["outcome"], heard[0][1]["error_class"]) == ("failure", error_class)

    def test_nothing_is_built_without_a_listener(self) -> None:
        platform_events.reset()
        with patch("app.api.routes.search.domain_from_email") as domain:
            _announce_search_end(_USER, "search", 0.0)
        domain.assert_not_called()


def _event(event_type: EventType) -> SimpleNamespace:
    return SimpleNamespace(event_type=event_type, payload={}, run_context=None)


class TestTurnEnd:
    def _timing(self, kind: str = "chat") -> AgentRunTiming:
        return AgentRunTiming(
            RunTimer(enabled=False), run_id="run-1", model="gpt-4", mode="quick", kind=kind,
            user={"orgId": "o1", "userId": "u1", "userEmail": "ada@example.com"}, provider="openAI",
        )

    def test_an_answered_turn(self, heard: list) -> None:
        timing = self._timing()
        timing.on_event(_event(EventType.TOOL_CALL))
        timing.on_event(_event(EventType.TEXT_MESSAGE_CONTENT))
        timing.on_event(_event(EventType.TEXT_MESSAGE_CONTENT))
        timing.end(_LOG, None, result=AgentResult(goal=Goal(description="q"), end_event="task_complete"))
        (name, p), = heard
        assert name == "answer.completed"
        assert {k: p[k] for k in ("kind", "org_id", "user_id", "email_domain", "chat_mode", "outcome", "tool_calls",
                                  "error_class", "model", "provider", "request_id")} == {
            "kind": "chat", "org_id": "o1", "user_id": "u1", "email_domain": "example.com", "chat_mode": "quick",
            "outcome": "success", "tool_calls": 1, "error_class": None, "model": "gpt-4", "provider": "openAI",
            "request_id": "req-1",
        }
        assert p["duration_seconds"] >= 0 and p["time_to_first_token_seconds"] >= 0

    def test_a_turn_that_never_streamed_has_no_first_token(self, heard: list) -> None:
        self._timing("agent").end(_LOG, "error", exc=ConnectionError("down"))
        p = heard[0][1]
        assert (p["kind"], p["outcome"], p["error_class"], p["time_to_first_token_seconds"]) == (
            "agent", "failure", "unavailable", None,
        )

    def test_a_failed_result_carries_its_class(self, heard: list) -> None:
        result = AgentResult(goal=Goal(description="q"), success=False, end_event="llm_call_failed", error_class="rate_limited")
        self._timing().end(_LOG, None, result=result)
        assert (heard[0][1]["outcome"], heard[0][1]["error_class"]) == ("failure", "rate_limited")

    @pytest.mark.parametrize("stop_reason", ["cancelled", "client_disconnect"])
    def test_a_stopped_turn(self, heard: list, stop_reason: str) -> None:
        self._timing().end(_LOG, stop_reason)
        assert (heard[0][1]["outcome"], heard[0][1]["error_class"]) == ("stopped", None)

    def test_a_route_exit_before_the_run(self, heard: list) -> None:
        log_turn_end(_LOG, "error", error_class="bad_request", code="x", duration_ms=1500, kind="agent", user=_USER)
        p = heard[0][1]
        assert (p["outcome"], p["error_class"], p["duration_seconds"], p["email_domain"]) == (
            "failure", "bad_request", 1.5, "example.com",
        )

    def test_an_end_line_without_a_kind_announces_nothing(self, heard: list) -> None:
        log_turn_end(_LOG, "done")
        AgentRunTiming(RunTimer(enabled=False), run_id="r", model=None, mode=None).end(_LOG, "done")
        assert heard == []


def _connector(run_sync: Any) -> MagicMock:  # noqa: ANN401
    connector = MagicMock()
    connector.connector_name = SimpleNamespace(value="Drive")
    connector.data_entities_processor = SimpleNamespace(org_id="o1")
    connector.run_sync = run_sync
    return connector


def _graph_provider() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING"})
    return gp


@pytest.mark.asyncio
class TestSyncEnd:
    async def test_a_run_that_finished(self, heard: list) -> None:
        async def run_sync() -> None:
            stats = run_context.current_run_stats()
            stats.records.update({run_context.RecordOutcome.NEW: 2, run_context.RecordOutcome.DELETED: 1})

        await run_sync_task(_connector(run_sync), "c1", _graph_provider(), MagicMock())
        (p,) = [p for name, p in heard if name == "connector.sync.completed"]
        assert {k: v for k, v in p.items() if k not in ("duration_seconds", "request_id")} == {
            "org_id": "o1", "connector": "Drive", "connector_id": "c1", "sync_kind": "incremental",
            "outcome": "success", "records_created": 2, "records_updated": 0, "records_deleted": 1, "error_class": None,
            "reason": None,
        }
        assert p["duration_seconds"] >= 0

    async def test_a_run_that_failed(self, heard: list) -> None:
        async def run_sync() -> None:
            raise TimeoutError

        with pytest.raises(TimeoutError):
            await run_sync_task(_connector(run_sync), "c1", _graph_provider(), MagicMock())
        (p,) = [p for name, p in heard if name == "connector.sync.completed"]
        assert (p["outcome"], p["error_class"], p["reason"]) == ("failure", "timeout", None)

    @pytest.mark.parametrize("cause", ["requested", "shutdown", "cancelled", "lease_lost"])
    async def test_a_stopped_run_says_why_it_stopped(self, heard: list, cause: str) -> None:
        coordinator = LocalSyncCoordinator(_LOG)
        _, lease = await coordinator.begin("c1")
        started = asyncio.Event()

        async def run_sync() -> None:
            started.set()
            await asyncio.Event().wait()

        task = await coordinator.spawn(
            lease, run_sync_task(_connector(run_sync), "c1", _graph_provider(), MagicMock(), lease=lease, coordinator=coordinator),
        )
        await started.wait()
        if cause == "requested":
            await coordinator.request_stop("c1")
        elif cause == "lease_lost":
            lease.lost.set()
        else:
            coordinator.shutting_down = cause == "shutdown"
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        (p,) = [p for name, p in heard if name == "connector.sync.completed"]
        assert (p["outcome"], p["error_class"], p["reason"]) == ("failure", "cancelled", cause)

    async def test_a_run_the_connector_declined_is_not_announced(self, heard: list) -> None:
        from app.connectors.core.base.connector.connector_service import (
            ConnectorSyncSkippedError,
        )

        async def run_sync() -> None:
            raise ConnectorSyncSkippedError("no_desktop")

        await run_sync_task(_connector(run_sync), "c1", _graph_provider(), MagicMock())
        assert [name for name, _p in heard if name == "connector.sync.completed"] == []


@pytest.mark.asyncio
async def test_removing_a_connector_is_announced(heard: list) -> None:
    from app.connectors.api.router import delete_connector_instance
    from tests.unit.connectors.api.test_router_part2 import (
        _make_instance,
        _make_request,
    )

    req = _make_request(is_admin=True)
    req.state.user["email"] = "ada@example.com"
    req.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(
        return_value=_make_instance(scope="team", created_by="u1"),
    )
    graph_provider = AsyncMock()
    graph_provider.check_connector_in_use = AsyncMock(return_value=[])
    graph_provider.update_nodes_if = AsyncMock(return_value=["c1"])
    req.app.container.messaging_producer.send_message = AsyncMock()
    with patch("app.connectors.api.router.check_beta_connector_access", new_callable=AsyncMock), \
         patch("app.connectors.api.router._validate_connector_deletion_permissions"):
        result = await delete_connector_instance("c1", req, graph_provider=graph_provider)
    assert result.status_code == 202
    (p,) = [p for name, p in heard if name == "connector.removed"]
    assert p == {
        "org_id": "o1", "user_id": "u1", "email_domain": "example.com", "connector": "GMAIL",
        "connector_id": "c1", "request_id": "req-1",
    }
