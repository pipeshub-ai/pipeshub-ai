"""`read_code` gives what it read a Citation ID.

Knowledge tools mint `refN` ids the answer cites as `[source](refN)`; code reads
minted none, so an answer built from code carried no citation links.
"""
import json
import logging
from collections.abc import Awaitable, Callable

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.knowledge_graph.listing_citations import (
    LISTING_CITATIONS_OFF_KEY,
)
from app.utils.citations import LISTED_FACTS_KEY

RECORD_ID = "rec-1"


class _Graph:
    async def get_records_by_record_ids(self, ids: list[str], org_id: str) -> list[dict]:
        return [{"_key": rid, "recordName": "b.py"} for rid in ids]


async def _no_names(*_args, **_kwargs) -> None:
    return None


@pytest.fixture
def read_code(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Awaitable[tuple[dict, dict]]]:
    state: dict = {"org_id": "org-1", "user_id": "user-1", "graph_provider": _Graph(), "blob_store": object()}
    instance = cg.CodeGraph(state)

    async def frontend(_cfg) -> str:
        return "https://app.example"

    lc = "app.agents.actions.knowledge_graph.listing_citations"
    monkeypatch.setattr(f"{lc}.resolve_frontend_url", frontend)
    monkeypatch.setattr(f"{lc}.attach_connector_instance_names", _no_names)

    async def run(impl_result: dict, **kwargs: object) -> tuple[dict, dict]:
        async def fake_impl(**_: object) -> dict:
            return dict(impl_result)

        monkeypatch.setattr(cg, "read_code_impl", fake_impl)
        _, out = await instance.read_code(connector_id="conn-1", file_path="a/b.py", **kwargs)
        return json.loads(out), state

    return run


def _block(start: int, end: int) -> dict:
    return {"start_line": start, "end_line": end, "code": "x"}


@pytest.mark.asyncio
async def test_read_gets_a_citation_id(read_code) -> None:
    result, state = await read_code(
        {"file_path": "a/b.py", "truncated": False, "blocks": [_block(1, 9), _block(10, 40)], "_record_id": RECORD_ID}
    )
    ref = result["cite"]
    assert ref.startswith("ref")
    assert f"[a/b.py]({ref})" in result["cite_note"]
    [record] = state["tool_records"]
    assert record["id"] == RECORD_ID
    assert record[LISTED_FACTS_KEY] == "a/b.py L1-40"


@pytest.mark.asyncio
async def test_symbol_read_cites_its_lines(read_code) -> None:
    _, state = await read_code(
        {"file_path": "a/b.py", "kind": "function", "code": "...", "start_line": 5, "end_line": 8,
         "_record_id": RECORD_ID},
        qualified_name="function:main",
    )
    assert state["tool_records"][0][LISTED_FACTS_KEY] == "a/b.py L5-8"


@pytest.mark.asyncio
async def test_reread_keeps_one_citation_id(read_code) -> None:
    first, _ = await read_code({"file_path": "a/b.py", "blocks": [_block(1, 9)], "_record_id": RECORD_ID})
    again, state = await read_code(
        {"file_path": "a/b.py", "blocks": [_block(20, 30)], "_record_id": RECORD_ID}, lines="20-30"
    )
    assert first["cite"] == again["cite"]
    [record] = state["tool_records"]
    assert record[LISTED_FACTS_KEY] == "a/b.py L1-9 · a/b.py L20-30"


@pytest.mark.asyncio
async def test_no_citation_off_route_or_on_error(read_code) -> None:
    result, state = await read_code({"error": "nope", "_record_id": RECORD_ID})
    assert "cite" not in result
    state[LISTING_CITATIONS_OFF_KEY] = True
    result, state = await read_code({"file_path": "a/b.py", "blocks": [_block(1, 2)], "_record_id": RECORD_ID})
    assert "cite" not in result
    assert not state.get("tool_records")


def test_api_route_turns_citations_off() -> None:
    from app.api.routes import code_graph as route

    class _Container:
        def logger(self) -> logging.Logger:
            return logging.getLogger("t")

        def config_service(self) -> None:
            return None

    repo = type("R", (), {"connector_id": "conn-1"})()
    toolset = route._toolset(_Container(), object(), "org-1", "user-1", repo)
    assert toolset._state[LISTING_CITATIONS_OFF_KEY] is True
