"""A file indexed as text (a build file, an interface definition) is readable by the code tools.

It has a record and text blocks but no `codeFiles` node, so `read_code`, `outline` and `search_code` used
to answer "No indexed code". They read its indexed text now: the file's own lines, said to be from the text.
"""
from __future__ import annotations

import pytest

from app.agents.actions.code_graph.ops import RecordAccess
from app.agents.actions.code_graph.read import outline_impl, read_code_impl
from app.agents.actions.code_graph.search import _records_holding, search_code_impl
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks

from .conftest import CONN, ORG, USER, FakeBlobStore, QueryGraphProvider

pytestmark = pytest.mark.asyncio

GN = "".join(f"line {n}\n" if n % 7 else "\n" for n in range(1, 401)) + "deps = [ \":needle\" ]\n"
GN_LINES = GN.split("\n")
PATH = "build/config/BUILD.gn"


def _store(text: str = GN, *, exact: bool = True) -> FakeBlobStore:
    container = plain_text_to_blocks(text).model_dump(mode="json")
    if not exact:
        for block in container["blocks"]:
            block["citation_metadata"] = None
    return FakeBlobStore({"v-t": {"block_containers": container}})


def _graph(**kwargs) -> QueryGraphProvider:
    graph = QueryGraphProvider(**kwargs)
    graph.add_text_file("rec-t", PATH, virtual_record_id="v-t")
    return graph


async def _read(graph=None, blob=None, **kwargs) -> dict:
    return await read_code_impl(
        graph_provider=graph or _graph(), connector_id=CONN, blob_store=blob or _store(),
        org_id=ORG, user_id=USER, file_path=kwargs.pop("file_path", PATH), **kwargs,
    )


def _code(out: dict) -> str:
    return "\n".join(b["code"] for b in out["blocks"])


class TestReadCode:
    async def test_a_line_range_returns_the_exact_lines_and_says_where_they_came_from(self) -> None:
        out = await _read(lines="5-15")
        assert "error" not in out
        assert out["source"] == "indexed_text"
        assert "indexed text" in out["note"]
        assert out["blocks"][0]["start_line"] == 5 and out["blocks"][0]["end_line"] == 15
        assert _code(out) == "\n".join(GN_LINES[4:15])

    async def test_a_range_across_blank_lines_and_window_boundaries_is_exact(self) -> None:
        out = await _read(lines="4-9", blob=_store("\n".join(["x" * 3000] * 5 + ["", "", "tail"]) + "\n"))
        assert _code(out).split("\n")[-1] == "tail"
        assert out["blocks"][0]["end_line"] == 8

    async def test_a_whole_file_read_has_its_text_and_stops_at_the_budget(self) -> None:
        out = await _read(max_lines=50)
        assert out["blocks"][0]["code"].split("\n") == GN_LINES[:50]
        assert out["truncated"] is True and "lines='51-" in out["next"]

    async def test_a_record_with_text_never_reads_as_empty(self) -> None:
        out = await _read()
        assert out["blocks"] and out["blocks"][0]["code"].strip()

    async def test_a_range_past_the_end_says_so_rather_than_returning_nothing(self) -> None:
        out = await _read(lines="9000-9010")
        assert out["blocks"] == [] and "has 401 lines" in out["note"]

    async def test_text_indexed_before_line_numbers_were_kept_is_read_and_flagged_approximate(self) -> None:
        out = await _read(blob=_store(exact=False), lines="1-3")
        assert _code(out).startswith("line 1\nline 2")
        assert "may not match the file" in out["note"] and "rendering" in out["note"] and "Re-index" in out["note"]

    async def test_a_path_with_a_prefix_the_index_lacks_finds_the_file(self) -> None:
        out = await _read(file_path=f"src/{PATH}", lines="1-2")
        assert out["file_path"] == PATH and "error" not in out

    async def test_a_symbol_of_a_text_file_is_a_miss(self) -> None:
        out = await _read(qualified_name="function:run")
        assert set(out) == {"error"}

    async def test_an_unreadable_text_file_is_the_same_miss_as_a_missing_one(self) -> None:
        denied = await _read(graph=_graph(deny_records=["rec-t"]))
        missing = await _read(file_path="build/nope.gn")
        assert set(denied) == set(missing) == {"error"}
        assert denied["error"].replace(PATH, "build/nope.gn") == missing["error"]

    async def test_another_connectors_text_file_is_a_miss(self) -> None:
        graph = _graph()
        graph.records["rec-t"]["connectorId"] = "conn-other"
        out = await _read(graph=graph)
        assert set(out) == {"error"}

    async def test_a_code_node_with_no_spans_falls_back_to_its_text(self) -> None:
        graph = _graph()
        graph.code_files["rec-t"] = PATH
        out = await _read(graph=graph, lines="1-2")
        assert out["source"] == "indexed_text" and _code(out) == "line 1\nline 2"

    async def test_a_file_with_code_spans_is_still_read_as_code(self) -> None:
        out = await read_code_impl(
            graph_provider=QueryGraphProvider(), connector_id=CONN, blob_store=FakeBlobStore({"v-b": {"block_containers": {
                "blocks": [{"code_metadata": {"qualified_name": "function:t", "kind": "function", "start_line": 1, "end_line": 2},
                            "data": {"text": "def t():\n    pass"}}], "block_groups": []}}}),
            org_id=ORG, user_id=USER, file_path="src/b.py",
        )
        assert "source" not in out


class TestNoText:
    async def test_a_blob_with_no_text_block_says_so_instead_of_answering_empty(self) -> None:
        blob = FakeBlobStore({"v-t": {"block_containers": {
            "blocks": [{"index": 0, "type": "table_row", "data": {"row": [1, 2]}}], "block_groups": []}}})
        out = await _read(blob=blob)
        assert out["blocks"] == [] and "No text is stored" in out["note"]
        outline = await outline_impl(graph_provider=_graph(), connector_id=CONN, blob_store=blob, org_id=ORG, user_id=USER, file_path=PATH)
        assert "No text is stored" in outline["note"]


class TestCrlfAndWindows:
    async def test_a_crlf_file_keeps_every_cr_across_windows(self) -> None:
        text = "".join(f"row {i}\r\n" for i in range(1, 2000))
        out = await _read(blob=_store(text), lines="1-1999", max_lines=3000)
        assert _code(out).split("\n") == text.split("\n")[:1999]

    async def test_blank_lines_across_a_window_boundary_keep_their_numbers(self) -> None:
        text = "x" * 3900 + "\n" + "\n" * 300 + "after\n"
        out = await _read(blob=_store(text), lines="302-302")
        assert _code(out) == "after"


class TestExactPath:
    async def test_a_text_file_at_the_exact_path_is_not_replaced_by_a_code_file_at_a_shorter_suffix(self) -> None:
        graph = QueryGraphProvider()
        graph.add_text_file("rec-t", "vendor/src/b.py", virtual_record_id="v-t")  # src/b.py is an indexed code file
        out = await _read(graph=graph, file_path="vendor/src/b.py", lines="5-15")
        assert "error" not in out
        assert out["source"] == "indexed_text" and out["file_path"] == "vendor/src/b.py"
        assert _code(out) == "\n".join(GN_LINES[4:15])


class TestOutline:
    async def test_a_text_file_has_line_spans_and_no_symbols(self) -> None:
        out = await outline_impl(graph_provider=_graph(), connector_id=CONN, blob_store=_store(),
                                 org_id=ORG, user_id=USER, file_path=PATH)
        assert "error" not in out
        assert out["source"] == "indexed_text" and out["symbols"] == []
        assert [s["lines"] for s in out["spans"]] == ["1-100", "101-200", "201-300", "301-400", "401-401"]
        assert out["spans"][0]["first_line"] == "line 1"
        assert "indexed text" in out["note"]

    async def test_an_unreadable_text_file_is_a_miss(self) -> None:
        out = await outline_impl(graph_provider=_graph(deny_records=["rec-t"]), connector_id=CONN, blob_store=_store(),
                                 org_id=ORG, user_id=USER, file_path=PATH)
        assert set(out) == {"error"}


class TestSearch:
    async def _search(self, pattern: str, graph=None, **kwargs) -> dict:
        return await search_code_impl(
            graph_provider=graph or _graph(), blob_store=_store(), connector_id=CONN, org_id=ORG, user_id=USER,
            pattern=pattern, mode="text", **kwargs,
        )

    async def test_a_string_in_a_text_only_file_is_found_at_its_line(self) -> None:
        out = await self._search(":needle", path=PATH)
        assert [(m["file_path"], m["line"]) for m in out["matches"]] == [(PATH, 401)]
        assert out["files_searched"] == 1

    async def test_a_regex_finds_every_line(self) -> None:
        out = await search_code_impl(
            graph_provider=_graph(), blob_store=_store(), connector_id=CONN, org_id=ORG, user_id=USER,
            pattern=r"^line 3\d$", mode="regex", path=PATH)
        assert [m["line"] for m in out["matches"]] == [n for n in range(30, 40) if n % 7]

    async def test_a_file_the_caller_cannot_read_is_not_searched(self) -> None:
        out = await self._search(":needle", graph=_graph(deny_records=["rec-t"]), path=PATH)
        assert "matches" not in out or out["matches"] == []

    async def test_the_keyword_index_candidates_include_text_only_files(self) -> None:
        graph = _graph()
        paths, records, _commits = await _records_holding(graph, ORG, CONN, ["v-t"], None, _access(graph))
        assert paths == {"rec-t": PATH} and set(records) == {"rec-t"}


def _access(graph: QueryGraphProvider) -> RecordAccess:
    return RecordAccess(graph, ORG, USER)


class TestGitHostFiles:
    """GitHub and GitLab name a file by an id or a web path, not its path; their files have a `codeFiles` node from sync."""

    async def test_a_gitlab_file_with_a_web_path_id_is_read_from_its_text(self) -> None:
        graph = QueryGraphProvider()
        graph.records["rec-g"] = {
            "_key": "rec-g", "orgId": ORG, "connectorId": CONN, "virtualRecordId": "v-t", "recordGroupId": "repo-1",
            "externalRecordId": "group/project/-/blob/main/build/config/BUILD.gn", "recordType": "CODE_FILE",
            "connectorName": "GITLAB", "indexingStatus": "COMPLETED",
        }
        graph.code_files["rec-g"] = PATH  # written at sync with the file's path
        out = await _read(graph=graph, lines="1-2")
        assert out["source"] == "indexed_text" and _code(out) == "line 1\nline 2"
        outline = await outline_impl(graph_provider=graph, connector_id=CONN, blob_store=_store(), org_id=ORG, user_id=USER, file_path=PATH)
        assert outline["source"] == "indexed_text"
        found = await search_code_impl(graph_provider=graph, blob_store=_store(), connector_id=CONN, org_id=ORG, user_id=USER,
                                       pattern=":needle", mode="text", path=PATH)
        assert [m["line"] for m in found["matches"]] == [401]


class TestOutlineOfCode:
    async def test_a_code_record_with_spans_but_no_named_symbol_stays_on_the_code_outline(self) -> None:
        """Top-level filler (imports, comments) has a span and no symbol: it is code, never 'a rendering to re-index'."""
        blob = FakeBlobStore({"v-b": {"block_containers": {"blocks": [{
            "index": 0, "code_metadata": {"kind": "imports", "start_line": 1, "end_line": 2},
            "data": {"text": "import os\nimport sys"}}], "block_groups": []}}})
        out = await outline_impl(graph_provider=QueryGraphProvider(), connector_id=CONN, blob_store=blob,
                                 org_id=ORG, user_id=USER, file_path="src/b.py")
        assert "source" not in out and out["symbols"] == [] and "re-index" not in str(out.get("note", "")).lower()


class TestOutlineChoosesByCodeSpans:
    """The text outline is for a file with no code spans at all; a record with spans, named or not, is code."""

    @pytest.mark.parametrize("named", [True, False])
    async def test_a_record_with_code_spans_never_gets_the_text_outline(self, named: bool) -> None:
        meta = {"kind": "function" if named else "imports", "start_line": 1, "end_line": 2}
        if named:
            meta["qualified_name"] = "function:t"
        blob = FakeBlobStore({"v-b": {"block_containers": {"blocks": [
            {"index": 0, "code_metadata": meta, "data": {"text": "def t():\n    pass"}}], "block_groups": []}}})
        out = await outline_impl(graph_provider=QueryGraphProvider(), connector_id=CONN, blob_store=blob,
                                 org_id=ORG, user_id=USER, file_path="src/b.py")
        assert "source" not in out and "spans" not in out
        assert [s["qualified_name"] for s in out["symbols"]] == (["function:t"] if named else [])

    async def test_a_record_with_no_code_span_and_text_gets_the_text_outline(self) -> None:
        out = await outline_impl(graph_provider=_graph(), connector_id=CONN, blob_store=_store(), org_id=ORG, user_id=USER, file_path=PATH)
        assert out["source"] == "indexed_text" and out["spans"] and out["symbols"] == []


class TestSearchProvenance:
    @pytest.fixture(autouse=True)
    def _fresh_line_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from collections import OrderedDict

        from app.agents.actions.code_graph import search

        # Both the entries and their size counter are process-wide: patched, so pytest restores them after each test.
        monkeypatch.setattr(search, "_LINE_CACHE", OrderedDict())
        monkeypatch.setattr(search, "_line_cache_size", 0)

    async def _search(self, blob: FakeBlobStore) -> dict:
        return await search_code_impl(graph_provider=_graph(), blob_store=blob, connector_id=CONN, org_id=ORG, user_id=USER,
                                      pattern=":needle", mode="text", path=PATH)

    async def test_matches_from_indexed_text_say_so(self) -> None:
        out = await self._search(_store())
        assert out["matches"][0]["source"] == "indexed_text"
        assert "no code index" in out["note"]

    async def test_matches_from_text_without_line_numbers_are_flagged_approximate(self) -> None:
        out = await self._search(_store(exact=False))
        assert out["matches"][0]["source"] == "indexed_text_approximate"
        assert "rendering" in out["note"] and "re-index" in out["note"]

    async def test_matches_in_code_carry_no_source(self) -> None:
        blob = FakeBlobStore({"v-b": {"block_containers": {"blocks": [{
            "code_metadata": {"qualified_name": "function:t", "kind": "function", "start_line": 1, "end_line": 2},
            "data": {"text": "def t():\n    return ':needle'"}}], "block_groups": []}}})
        out = await search_code_impl(graph_provider=QueryGraphProvider(), blob_store=blob, connector_id=CONN, org_id=ORG,
                                     user_id=USER, pattern=":needle", mode="text", path="src/b.py")
        assert out["matches"] and "source" not in out["matches"][0]


def test_a_line_indented_past_a_window_keeps_its_indentation() -> None:
    from app.modules.parsers.text.plain_text_parser import _numbered_windows

    windows = _numbered_windows(" " * 4010 + "x\nnext\n")
    assert "".join(text for _, text in windows).startswith(" " * 4010 + "x")
    assert windows[0][0] == 1


_BOUNDED = ("rfind", "find", "index", "rindex", "startswith", "endswith", "join")  # take bounds, or read no string of the line
_WHOLE_SCANS = ("max", "min", "sum", "any", "all", "sorted", "set", "frozenset", "list", "tuple", "bytes", "bytearray", "reversed")


def _work(text: str) -> tuple[int, int, int, int]:
    """``(windows, characters scanned, python lines run, unsized scans)`` for cutting *text* into windows.

    Characters scanned: every str or bytes method that reads its whole string (strip, isspace, split, count, encode, ...).
    Unsized scans: calls that read their argument whole without a size we can see (a regex, max, any, sorted, ...) and ``in``
    tests (``CONTAINS_OP``), counted by how many run."""
    import dis
    import re
    import sys

    from app.modules.parsers.text import plain_text_parser as parser

    scanned = lines_run = unsized = 0
    parser_file = parser.__file__
    contains = dis.opmap["CONTAINS_OP"]

    def profile(frame, event, arg) -> None:
        nonlocal scanned, unsized
        if event != "c_call":
            return
        owner = getattr(arg, "__self__", None)
        if isinstance(owner, (str, bytes, bytearray)) and arg.__name__ not in _BOUNDED:
            scanned += len(owner)
        elif isinstance(owner, re.Pattern) or (owner is None or type(owner).__module__ == "builtins") and getattr(arg, "__name__", "") in _WHOLE_SCANS:
            unsized += 1

    def trace(frame, event, arg):  # noqa: ANN202
        nonlocal lines_run, unsized
        if frame.f_code.co_filename != parser_file:
            return None
        frame.f_trace_opcodes = True
        if event == "line":
            lines_run += 1
        elif event == "opcode" and frame.f_code.co_code[frame.f_lasti] == contains:
            unsized += 1
        return trace

    outer_trace, outer_profile = sys.gettrace(), sys.getprofile()  # coverage or a debugger may be running: put it back
    sys.setprofile(profile)
    sys.settrace(trace)
    try:
        windows = parser._numbered_windows(text)
    finally:
        sys.settrace(outer_trace)
        sys.setprofile(outer_profile)
    return len(windows), scanned, lines_run, unsized


def test_cutting_a_long_line_does_work_linear_in_its_length() -> None:
    """A scan of the whole line per window (strip, isspace, a regex, ``in``, max, a Python loop over its characters) is
    quadratic: it fails here."""
    from app.modules.parsers.text import plain_text_parser as parser

    work = {}
    for windows in (25, 50, 100):
        text = " " * (parser.WINDOW_CHARS * windows) + "x\nnext\n"
        count, scanned, lines_run, unsized = _work(text)
        assert count > windows
        work[windows] = (scanned / len(text), lines_run / windows, unsized / windows)
    # Per character scanned and per window cut, the work does not grow with the line: doubling the line doubles the work.
    assert work[100][0] <= work[25][0] * 1.5 and work[100][0] <= 12, work
    assert work[100][1] <= work[25][1] * 1.5 + 5, work
    # Scans of unknown size are a handful per run, not one per window.
    assert work[100][2] <= 0.1, work


def test_the_work_counter_restores_a_trace_and_profile_hook_installed_before_it_even_when_the_parser_raises() -> None:
    import sys
    from unittest.mock import patch

    from app.modules.parsers.text import plain_text_parser as parser

    def outer_trace(frame, event, arg):  # noqa: ANN202
        return outer_trace

    def outer_profile(frame, event, arg) -> None:
        return None

    before = sys.gettrace(), sys.getprofile()
    sys.settrace(outer_trace)
    sys.setprofile(outer_profile)
    try:
        _work("a\nb\n")
        assert (sys.gettrace(), sys.getprofile()) == (outer_trace, outer_profile)
        with patch.object(parser, "_numbered_windows", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
            _work("a\n")
        assert (sys.gettrace(), sys.getprofile()) == (outer_trace, outer_profile)
    finally:
        sys.settrace(before[0])
        sys.setprofile(before[1])
