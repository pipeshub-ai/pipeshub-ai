"""A request's deadline, set by a route and read by the steps under it."""

import asyncio
import logging
import re
from pathlib import Path

import pytest

from app.core.db.uow import ABORT_TIMEOUT_S
from app.utils import request_deadline as rd
from app.utils.request_deadline import (
    MAX_DEADLINE_SECONDS,
    code_graph_deadline_seconds,
    deadline_after,
    graph_view_deadline_seconds,
    knowledge_hub_deadline_seconds,
    search_deadline_seconds,
    seconds_left,
)

GATEWAY_KB_CONTROLLERS = (
    Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules/knowledge_base/controllers/kb_controllers.ts"
)
NODE_SRC = Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules"


def test_no_deadline_unless_one_is_set() -> None:
    assert seconds_left() is None
    with deadline_after(None):
        assert seconds_left() is None


def test_a_deadline_counts_down_and_ends_with_its_block() -> None:
    with deadline_after(10):
        left = seconds_left()
        assert left is not None and 9 < left <= 10
    assert seconds_left() is None


def test_an_earlier_deadline_already_set_is_kept() -> None:
    with deadline_after(5):
        with deadline_after(60):
            left = seconds_left()
            assert left is not None and left <= 5
        with deadline_after(1):
            left = seconds_left()
            assert left is not None and left <= 1


@pytest.mark.asyncio
async def test_tasks_started_inside_share_it() -> None:
    async def read() -> float | None:
        return seconds_left()

    with deadline_after(10):
        lefts = await asyncio.gather(read(), read())
    assert all(left is not None and left <= 10 for left in lefts)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 50.0), ("", 50.0), ("45", 45.0), ("2.5", 2.5), ("0", None), ("-3", None), ("soon", 50.0),
     ("nan", 50.0), ("inf", 50.0), ("-inf", 50.0)],
)
def test_the_search_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    if raw is None:
        monkeypatch.delenv("SEARCH_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", raw)
    assert search_deadline_seconds() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 50.0), ("", 50.0), ("45", 45.0), ("0", None), ("-1", None), ("soon", 50.0), ("nan", 50.0)],
)
def test_the_knowledge_hub_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    """Inside the gateway's 60 s wait for a listing by default; 0 or less turns it off."""
    if raw is None:
        monkeypatch.delenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raw)
    assert knowledge_hub_deadline_seconds() == expected


def test_the_default_knowledge_hub_deadline_ends_before_the_gateway_stops_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway gives a listing ``KNOWLEDGE_HUB_NODES_TIMEOUT_MS`` and then answers 504. A deadline at or past that
    sends the "busy, try again" 503 to a caller that has already left. The wait is read from the gateway's own source,
    so a change on either side is seen here."""
    source = GATEWAY_KB_CONTROLLERS.read_text(encoding="utf-8")
    declared = re.search(r"^export const KNOWLEDGE_HUB_NODES_TIMEOUT_MS = ([\d_]+);", source, re.MULTILINE)
    assert declared, f"KNOWLEDGE_HUB_NODES_TIMEOUT_MS is not declared as a plain number in {GATEWAY_KB_CONTROLLERS}"
    gateway_wait_seconds = int(declared.group(1)) / 1000
    monkeypatch.delenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", raising=False)
    default = knowledge_hub_deadline_seconds()
    assert default is not None
    assert default < gateway_wait_seconds



@pytest.fixture(autouse=True)
def _fresh_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clamped setting is remembered process-wide (warned once); each test starts with none."""
    monkeypatch.setattr(rd, "_CLAMPED", set())

@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 45.0), ("", 45.0), ("12.5", 12.5), ("0", None), ("-1", None), ("abc", 45.0), ("nan", 45.0),
     ("300", 300.0), ("3e6", MAX_DEADLINE_SECONDS), ("1e308", MAX_DEADLINE_SECONDS)],
)
def test_the_code_graph_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    if raw is None:
        monkeypatch.delenv("CODE_GRAPH_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CODE_GRAPH_DEADLINE_SECONDS", raw)
    assert code_graph_deadline_seconds() == expected


def test_the_default_code_graph_deadline_ends_before_node_stops_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP server (``TIMEOUT_MS``) and the web relay for a code tool (``CODE_TOOL_TIMEOUT_MS``) stop waiting at 60 s.
    The 503 must reach them first, after a cancelled PostgreSQL unit's rollback wait (``ABORT_TIMEOUT_S``)."""
    waits = []
    for rel, name in (("mcp/code-graph.tools.ts", "TIMEOUT_MS"),
                      ("enterprise_search/routes/code-graph.routes.ts", "CODE_TOOL_TIMEOUT_MS")):
        declared = re.search(rf"^const {name} = ([\d_]+);", (NODE_SRC / rel).read_text(encoding="utf-8"), re.MULTILINE)
        assert declared, f"{name} is not declared as a plain number in {rel}"
        waits.append(int(declared.group(1)) / 1000)
    monkeypatch.delenv("CODE_GRAPH_DEADLINE_SECONDS", raising=False)
    default = code_graph_deadline_seconds()
    assert default is not None
    assert default + ABORT_TIMEOUT_S < min(waits), (default, waits)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 20.0), ("", 20.0), ("7.5", 7.5), ("0", None), ("-1", None), ("abc", 20.0), ("nan", 20.0),
     ("3e6", MAX_DEADLINE_SECONDS), ("1e308", MAX_DEADLINE_SECONDS)],
)
def test_the_graph_view_deadline_setting(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float | None) -> None:
    if raw is None:
        monkeypatch.delenv("GRAPH_VIEW_DEADLINE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", raw)
    assert graph_view_deadline_seconds() == expected


def test_the_default_graph_view_deadline_answers_before_the_gateway_relay_stops_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The graph explorer's relay (``TIMEOUT_MS``) stops waiting at 30 s; the 503 must reach it first, after a cancelled
    PostgreSQL unit's rollback wait (``ABORT_TIMEOUT_S``)."""
    rel = "enterprise_search/routes/graph-view.routes.ts"
    declared = re.search(r"^const TIMEOUT_MS = ([\d_]+);", (NODE_SRC / rel).read_text(encoding="utf-8"), re.MULTILINE)
    assert declared, f"TIMEOUT_MS is not declared as a plain number in {rel}"
    monkeypatch.delenv("GRAPH_VIEW_DEADLINE_SECONDS", raising=False)
    default = graph_view_deadline_seconds()
    assert default is not None and default + ABORT_TIMEOUT_S < int(declared.group(1)) / 1000, default


def test_a_huge_deadline_is_clamped_below_the_stores_limits_and_logged_once(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    """PostgreSQL's statement_timeout (int ms) overflows past ~2.1e6 s and the Neo4j driver on 1e308: unclamped, every
    read would fail. The cap is above every caller's wait (at most the local-repos proxy's 120 s)."""
    assert 120 < MAX_DEADLINE_SECONDS < 2**31 / 1000
    monkeypatch.setenv("GRAPH_VIEW_DEADLINE_SECONDS", "1e7")
    caplog.set_level(logging.WARNING, logger=rd.__name__)
    assert [graph_view_deadline_seconds() for _ in range(3)] == [MAX_DEADLINE_SECONDS] * 3
    lines = [r for r in caplog.records if r.getMessage() == "request_deadline.clamped"]
    assert [(r.setting, r.max_seconds) for r in lines] == [("GRAPH_VIEW_DEADLINE_SECONDS", MAX_DEADLINE_SECONDS)]
