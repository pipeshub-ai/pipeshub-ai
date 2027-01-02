"""CG12: the code tools mark generated code and list it after hand-written code."""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.code_graph import ops, search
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
         patch.object(ops, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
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
         patch.object(ops, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
         patch.object(search, "attach_file_paths", AsyncMock()), \
         patch.object(search, "get_record_roles", AsyncMock(return_value={"gen": GENERATED_ROLE})):
        out = await search._by_identifier(graph, "o", "c", "GetUser", None, None, 10, include_tests=True, access=None)
    assert [m.get("generated", False) for m in out["matches"]] == [False, True]


async def test_text_search_reads_hand_written_files_before_generated_ones_under_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """F5 / N15: generated files go last before the file cap, so a stub that sorts first by path never takes the slot."""
    from collections import OrderedDict

    # The line cache and its size counter are process-wide: patched, so pytest restores them after the test.
    monkeypatch.setattr(search, "_LINE_CACHE", OrderedDict())
    monkeypatch.setattr(search, "_line_cache_size", 0)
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


async def test_text_search_orders_files_sharing_a_path_by_record_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two repos with the same path: the record id breaks the tie, so offset pages do not depend on set order."""
    from collections import OrderedDict

    monkeypatch.setattr(search, "_LINE_CACHE", OrderedDict())
    monkeypatch.setattr(search, "_line_cache_size", 0)
    reader = MagicMock()
    reader.read_record = AsyncMock(side_effect=lambda vrid, _org: vrid)
    for keys in (["r2", "r1"], ["r1", "r2"]):
        paths = dict.fromkeys(keys, "src/shared.py")
        records = {k: {"virtualRecordId": f"v-{k}", "updatedAtTimestamp": 1, "indexingStatus": "COMPLETED"} for k in keys}
        with patch.object(search, "get_record_roles", AsyncMock(return_value={})), \
             patch.object(search, "record_artifact_reader", MagicMock(return_value=reader)), \
             patch.object(search, "_loaded_lines", MagicMock(side_effect=lambda vrid: [(1, f"x = 1  # {vrid}")])):
            grep = await search._grep(MagicMock(), MagicMock(), "o", re.compile("x"), paths, records, include_tests=True)
        assert [m["text"].split("# ")[1] for m in grep.matches] == ["v-r1", "v-r2"]


async def test_a_page_with_generated_matches_says_what_they_are() -> None:
    page = {"mode": "identifier", "matches": [{"qualified_name": "GetUser", "generated": True}]}
    with patch.object(search, "_search_code", AsyncMock(return_value=dict(page))):
        out = await search.search_code_impl(pattern="GetUser")
    assert "generated_from" in out["note"]
    with patch.object(search, "_search_code", AsyncMock(return_value={"mode": "identifier", "matches": [{"qualified_name": "x"}]})):
        assert "note" not in await search.search_code_impl(pattern="x")


async def test_a_generated_test_file_keeps_its_test_role() -> None:
    """The test filter reads the role: a header-generated test file is still a test, so include_tests=False leaves it out."""
    graph = _graph([{"_key": "t", "orgId": "o", "fileRole": "test"}], [{"_key": "t", "orgId": "o", "reason": GENERATED_SYMBOLS_ONLY}])
    assert await get_record_roles(graph, "o", {"t"}) == {"t": "test"}


async def test_external_search_lists_hand_written_callers_before_generated_ones() -> None:
    rows = [
        {"_key": "b1", "orgId": "o", "recordId": "gen", "filePath": "api/a.pb.go", "startLine": 1, "qualifiedName": "a",
         "externalRefs": ["grpc:Dial"]},
        {"_key": "b2", "orgId": "o", "recordId": "src", "filePath": "svc/z.go", "startLine": 1, "qualifiedName": "z",
         "externalRefs": ["grpc:Dial"]},
    ]
    graph = MagicMock()
    graph.find_blocks_by_external_ref_prefix = AsyncMock(return_value=rows)
    with patch.object(search, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
         patch.object(ops, "_readable_only", AsyncMock(side_effect=lambda _a, b: b)), \
         patch.object(search, "attach_file_paths", AsyncMock()), \
         patch.object(search, "get_record_roles", AsyncMock(return_value={"gen": GENERATED_ROLE})):
        out = await search._by_external(graph, "o", "c", "grpc", None, None, None, 1, include_tests=True, access=None,
                                        user_id="u")
    assert [m["qualified_name"] for m in out["matches"]] == ["z"]
    assert out["truncated"]


@pytest.mark.parametrize(("symbols_only", "complete"), [(True, False), (False, True)])
async def test_a_keyword_search_is_not_complete_while_generated_files_have_no_keyword_entries(symbols_only: bool, complete: bool) -> None:
    grep = MagicMock(files_capped=False, unreadable=False, note_shown=AsyncMock())
    grep.result = MagicMock(return_value={"matches": []})
    with patch.object(search, "_lexical_candidates", AsyncMock(return_value=([], None))), \
         patch.object(search, "_records_holding", AsyncMock(return_value=({}, {}, {}))), \
         patch.object(search, "_grep", AsyncMock(return_value=grep)), \
         patch.object(search, "_residue_backfilled", AsyncMock(return_value=True)), \
         patch.object(search, "indexing_behind", AsyncMock(return_value=False)), \
         patch.object(search, "symbols_only_in_scope", AsyncMock(return_value=symbols_only)):
        out = await search._by_index(MagicMock(), MagicMock(), MagicMock(), "o", "u", "c", re.compile(r"\bGetUser\b"), "regex", None, 10,
                                     include_tests=True, access=None)
    assert out["complete"] is complete
    assert ("navigation only" in out.get("note", "")) is symbols_only


async def test_the_symbols_only_check_asks_for_the_connector_s_generated_records_and_doubts_on_failure() -> None:
    from app.agents.actions.code_graph.ops import symbols_only_in_scope

    graph = MagicMock()
    graph.has_nodes_by_filters = AsyncMock(return_value=False)
    assert not await symbols_only_in_scope(graph, "o", "c", {"g1"})
    kwargs = graph.has_nodes_by_filters.await_args.kwargs
    assert kwargs["filters"]["reason"] == GENERATED_SYMBOLS_ONLY and kwargs["in_filters"] == {"recordGroupId": ["g1"]}
    graph.has_nodes_by_filters = AsyncMock(side_effect=RuntimeError("down"))
    assert await symbols_only_in_scope(graph, "o", "c", None)
