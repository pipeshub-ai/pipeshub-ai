"""A coding engine reads a tool's result through the gateway, which cuts past its cap without the tool knowing: a
long listing's middle went, the answer's cursor with it, and the advice left was to make the same call again, for
ever. The call now runs knowing the cap, so navigate fits its page to it and every row arrives.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from harness_core.context.results import running_result_cap
from harness_core.gateway import McpResult
from harness_core.gateway.disclosure import CALL_TOOL, unwrap_call
from harness_core.gateway.result_cap import ENGINE_RESULT_CAP_CHARS
from harness_core.testing.contracts.tool_endpoint import build_endpoint, claims_for
from tests.unit.agents.actions.knowledge_graph.test_navigate_fits_the_model_window import (
    _CURSOR,
    _ROW_ID,
    _stored_row,
    _tool,
)
from tests.unit.harness.gateway.support import GatewayServer, served
from tests.unit.harness.gateway.test_ph_contract import ph_served

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

NAVIGATE = "knowledgegraph__navigate"
# Long enough that a page of 200 is past the engine's cap.
ROWS = [
    {
        **_stored_row(i, 1),
        "id": f"{i:08x}-1111-4222-8333-944445555666",
        "name": f"PROJ-{i} Improve the login flow for the new users of the app",
        "webUrl": f"https://acme.atlassian.net/browse/PROJ-{i}",
        "createdAt": 1_700_000_000_000,
        "updatedAt": 1_710_000_000_000,
    }
    for i in range(454)
]


class _Navigates:
    """A gateway endpoint whose one tool is the real navigate, run in a task of its own as the real endpoint's is."""

    def __init__(self, max_result_chars: int | None = None, *, shelved: list[str] | None = None) -> None:
        self.binding = build_endpoint().endpoint.binding
        self.tool, _ = _tool(ROWS)
        self.shelved = shelved
        if max_result_chars is not None:
            self.max_result_chars = max_result_chars

    async def list_tools(self, claims: object) -> tuple:
        return ()

    async def call_tool(self, claims: object, name: str, arguments: dict, **_: object) -> McpResult:
        if name == CALL_TOOL:
            name, arguments = unwrap_call(arguments)
        assert name == NAVIGATE
        ok, text = await asyncio.ensure_future(self.tool.navigate(**arguments))
        return McpResult(text=text, is_error=not ok, disposition="executed", retryable=False)


class _Shelves(_Navigates):
    """One whose run keeps navigate's long results in files: the engine loses nothing of them."""

    def shelves(self, tool: str) -> bool:
        return tool == NAVIGATE

    async def shelve(self, name: str, text: str) -> str:
        self.shelved.append(text)
        return f"/pipeshub/knowledge/{name}.md"


@pytest.fixture
async def server() -> AsyncIterator[GatewayServer]:
    async with GatewayServer().running() as running:
        yield running


@pytest.mark.parametrize("cap", [None, 8_000], ids=["the release's cap", "a run's smaller cap"])
@pytest.mark.parametrize("via", [NAVIGATE, CALL_TOOL])
@pytest.mark.parametrize("limit", [50, 100, 200])
async def test_an_engine_reaches_every_row_of_a_long_listing(
    server: GatewayServer, limit: int, via: str, cap: int | None,
) -> None:
    endpoint = _Navigates(cap)
    seen: list[str] = []
    cursor = None
    async with served(server, endpoint) as mcp:
        for _ in range(len(ROWS)):
            arguments = {"node_id": "space-1", "limit": limit, **({"cursor": cursor} if cursor else {})}
            sent = {"name": NAVIGATE, "arguments": arguments} if via == CALL_TOOL else arguments
            answer = (await mcp.call_tool(claims_for(endpoint.binding), via, sent)).text
            assert len(answer) <= (cap or ENGINE_RESULT_CAP_CHARS)
            assert "not shown" not in answer and "was cut" not in answer
            seen += _ROW_ID.findall(answer)
            follow = _CURSOR.search(answer)
            if not follow:
                break
            cursor = follow[1]
    assert seen == [row["id"] for row in ROWS]


async def test_a_listing_that_is_kept_whole_is_not_fitted(server: GatewayServer) -> None:
    arguments = {"node_id": "space-1", "limit": 200}
    shelves = _Shelves(shelved=[])
    async with served(server, shelves) as mcp:
        await mcp.call_tool(claims_for(shelves.binding), NAVIGATE, arguments)
    through_ph = _Navigates()
    async with ph_served(server, through_ph) as ph:
        whole = await ph.call_tool(claims_for(through_ph.binding), NAVIGATE, arguments)
    for text in (shelves.shelved[0], whole.text):
        assert len(text) > ENGINE_RESULT_CAP_CHARS and len(_ROW_ID.findall(text)) == 200


async def test_the_real_endpoint_runs_a_tool_knowing_the_cap(
    server: GatewayServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = build_endpoint()
    claims = claims_for(world.endpoint.binding)
    invoker = world.endpoint._invoker
    invoke, told = invoker.invoke, []

    async def noted(*args: object, **kwargs: object) -> object:
        told.append(running_result_cap(None))
        return await invoke(*args, **kwargs)

    monkeypatch.setattr(invoker, "invoke", noted)
    async with served(server, world.endpoint) as mcp:
        await mcp.call_tool(claims, "lookup", {"q": "a"})
    async with ph_served(server, world.endpoint) as through_ph:
        await through_ph.call_tool(claims, "lookup", {"q": "b"})
    assert told == [ENGINE_RESULT_CAP_CHARS, None]
