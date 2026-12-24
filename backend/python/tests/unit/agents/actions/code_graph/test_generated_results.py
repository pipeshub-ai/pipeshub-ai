"""CG12: the code tools mark generated code and list it after hand-written code."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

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
    assert hidden == 0
    by_id = {b["recordId"]: b for b in kept}
    ref = SymbolRef.from_block(by_id["gen"])
    assert ref["generated"] is True
    assert ref["generated_from"] == "api/user.proto" and ref["generated_from_inferred"] is True
    assert "generated" not in SymbolRef.from_block(by_id["src"])


async def test_identifier_search_itself_lists_hand_written_before_generated() -> None:
    """Kills N14: the production sort in ``_by_identifier``, not a copy of it in the test (reviewer probe)."""
    rows = [
        {"_key": "b1", "orgId": "o", "recordId": "gen", "name": "GetUser", "filePath": "api/a_grpc.pb.go", "startLine": 1,
         "qualifiedName": "GetUser"},
        {"_key": "b2", "orgId": "o", "recordId": "src", "name": "GetUser", "filePath": "svc/z.go", "startLine": 1,
         "qualifiedName": "GetUser"},
    ]
    graph = MagicMock()
    graph.get_documents_paginated = AsyncMock(return_value=rows)
    with patch.object(search, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
         patch.object(search, "attach_file_paths", AsyncMock()), \
         patch.object(search, "get_record_roles", AsyncMock(return_value={"gen": GENERATED_ROLE})):
        out = await search._by_identifier(graph, "o", "c", "GetUser", None, None, 10, include_tests=True, access=None)
    assert [m.get("generated", False) for m in out["matches"]] == [False, True]


async def test_text_search_reads_hand_written_files_before_generated_ones_under_the_cap() -> None:
    """F5 / N15: generated files go last before the file cap, so a stub that sorts first by path never takes the slot."""
    paths = {"gen": "api/a_pb.go", "src": "svc/z.go"}
    records = {k: {"virtualRecordId": f"v-{k}", "updatedAtTimestamp": 1, "indexingStatus": "COMPLETED"} for k in paths}
    reader = MagicMock()
    reader.read_record = AsyncMock(side_effect=lambda vrid, _org: vrid)
    with patch.object(search, "get_record_roles", AsyncMock(return_value={"gen": GENERATED_ROLE})), \
         patch.object(search, "record_artifact_reader", MagicMock(return_value=reader)), \
         patch.object(search, "_loaded_lines", MagicMock(side_effect=lambda vrid: [(1, f"func GetUser() // {vrid}")])), \
         patch.object(search, "_TEXT_SEARCH_FILES", 1):
        grep = await search._grep(MagicMock(), MagicMock(), "o", re.compile("GetUser"), paths, records, include_tests=True)
    assert [m["file_path"] for m in grep.matches] == ["svc/z.go"]
    assert grep.files_capped


async def test_a_page_with_generated_matches_says_what_they_are() -> None:
    page = {"mode": "identifier", "matches": [{"qualified_name": "GetUser", "generated": True}]}
    with patch.object(search, "_search_code", AsyncMock(return_value=dict(page))):
        out = await search.search_code_impl(pattern="GetUser")
    assert "generated_from" in out["note"]
    with patch.object(search, "_search_code", AsyncMock(return_value={"mode": "identifier", "matches": [{"qualified_name": "x"}]})):
        assert "note" not in await search.search_code_impl(pattern="x")
