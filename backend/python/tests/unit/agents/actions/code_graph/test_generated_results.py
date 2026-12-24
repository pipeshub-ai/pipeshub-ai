"""CG12: the code tools mark generated code and list it after hand-written code."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.agents.actions.code_graph import search
from app.agents.actions.code_graph.ops import (
    GENERATED_ROLE,
    SymbolRef,
    get_record_roles,
)
from app.utils.user_errors import GENERATED_SYMBOLS_ONLY

pytestmark = pytest.mark.asyncio


def _graph(code_files: list[dict], records: list[dict]) -> AsyncMock:
    graph = AsyncMock()

    async def rows(*, collection: str, **_: object) -> list[dict]:
        return code_files if collection == "codeFiles" else records

    graph.get_nodes_by_field_in = AsyncMock(side_effect=rows)
    return graph


async def test_a_file_indexed_symbols_only_for_its_header_reads_as_generated() -> None:
    graph = _graph(
        [{"_key": "a", "orgId": "o", "fileRole": "source"}, {"_key": "b", "orgId": "o", "fileRole": "generated"}],
        [{"_key": "a", "orgId": "o", "reason": GENERATED_SYMBOLS_ONLY}, {"_key": "c", "orgId": "x", "reason": GENERATED_SYMBOLS_ONLY}],
    )
    roles = await get_record_roles(graph, "o", {"a", "b", "c"})
    assert roles == {"a": GENERATED_ROLE, "b": GENERATED_ROLE}  # another org's row is never read as this one's


async def test_a_failed_reason_read_raises() -> None:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(side_effect=[[{"_key": "a", "orgId": "o", "fileRole": "source"}], RuntimeError("down")])
    with pytest.raises(RuntimeError):
        await get_record_roles(graph, "o", {"a"})


async def test_exact_name_matches_list_hand_written_code_before_generated_code() -> None:
    blocks = [
        {"recordId": "gen", "name": "GetUser", "filePath": "api/user_grpc.pb.go", "startLine": 1, "qualifiedName": "GetUser"},
        {"recordId": "src", "name": "GetUser", "filePath": "svc/user.go", "startLine": 1, "qualifiedName": "GetUser"},
    ]
    with patch.object(search, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
         patch.object(search, "attach_file_paths", AsyncMock()), \
         patch.object(search, "get_record_roles", AsyncMock(return_value={"gen": GENERATED_ROLE})):
        kept, hidden = await search._in_scope(AsyncMock(), "o", blocks, None, include_tests=False, access=None)
    kept.sort(key=lambda b: (b.get("name") != "GetUser", bool(b.get("generated"))))  # the identifier search's order
    assert [b["recordId"] for b in kept] == ["src", "gen"] and hidden == 0
    ref = SymbolRef.from_block(kept[1])
    assert ref["generated"] is True
    assert ref["generated_from"] == "api/user.proto" and ref["generated_from_inferred"] is True
    assert "generated" not in SymbolRef.from_block(kept[0])


async def test_a_page_with_generated_matches_says_what_they_are() -> None:
    page = {"mode": "identifier", "matches": [{"qualified_name": "GetUser", "generated": True}]}
    with patch.object(search, "_search_code", AsyncMock(return_value=dict(page))):
        out = await search.search_code_impl(pattern="GetUser")
    assert "generated_from" in out["note"]
    with patch.object(search, "_search_code", AsyncMock(return_value={"mode": "identifier", "matches": [{"qualified_name": "x"}]})):
        assert "note" not in await search.search_code_impl(pattern="x")
