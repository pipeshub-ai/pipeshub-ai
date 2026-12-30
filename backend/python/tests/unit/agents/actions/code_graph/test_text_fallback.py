"""A file indexed as text (a build file, an interface definition) is readable by the code tools.

It has a record and text blocks but no `codeFiles` node, so `read_code`, `outline` and `search_code` used
to answer "No indexed code". They read its indexed text now: the file's own lines, said to be from the text.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.agents.actions.code_graph.ops import RecordAccess
from app.agents.actions.code_graph.read import outline_impl, read_code_impl
from app.agents.actions.code_graph.search import _records_holding, search_code_impl
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks

from .conftest import CONN, ORG, USER, FakeBlobStore, QueryGraphProvider

if TYPE_CHECKING:
    from collections.abc import Callable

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

    @pytest.mark.parametrize("lines", ["[5, 15]", "[5-15]", "5, 15", " 5 - 15 "])
    async def test_a_range_written_as_a_list_reads_the_same_lines(self, lines: str) -> None:
        # Models send "[5, 15]" as often as "5-15"; refusing it cost a quarter of one model's reads.
        out = await _read(lines=lines)
        assert "error" not in out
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


_CHARGED = [0]  # characters the parser read, as counted by _Counted and the patched module functions
_FREE = {
    "__new__", "__class__", "__getattribute__", "__init_subclass__", "__subclasshook__", "__dir__", "__doc__", "__len__",
    "__hash__", "__sizeof__", "__reduce__", "__reduce_ex__", "__getnewargs__",
    "__setattr__", "__delattr__", "__init__", "__getstate__", "maketrans", "__mod__", "__rmod__",
}
_BOUNDED = {"find", "rfind", "index", "rindex", "count"}  # read start..end, not the whole string
_AFFIX = {"startswith", "endswith"}  # compare only the prefix or suffix they are given


def _wrap(name: str) -> Callable[..., object]:
    original = getattr(str, name)

    def method(self: str, *args: object, **kwargs: object) -> object:
        if name in _AFFIX:
            lo = args[1] if len(args) > 1 and isinstance(args[1], int) else 0
            hi = args[2] if len(args) > 2 and isinstance(args[2], int) else len(self)
            candidates = args[0] if args and isinstance(args[0], tuple) else args[:1]
            longest = max((len(c) for c in candidates if isinstance(c, str)), default=0)
            _CHARGED[0] += min(longest, max(0, min(hi, len(self)) - max(lo, 0)))
        elif name in _BOUNDED:
            lo = args[1] if len(args) > 1 and isinstance(args[1], int) else 0
            hi = args[2] if len(args) > 2 and isinstance(args[2], int) else len(self)
            _CHARGED[0] += max(0, min(hi, len(self)) - max(lo, 0))
        elif name == "__getitem__" and args and isinstance(args[0], slice):
            _CHARGED[0] += len(range(*args[0].indices(len(self))))
        elif name == "__getitem__":
            _CHARGED[0] += 1
        else:
            _CHARGED[0] += len(self)
        result = original(self, *args, **kwargs)
        if isinstance(result, str) and type(result) is str:
            return _Counted(result)
        if isinstance(result, list):
            return [_Counted(item) if type(item) is str else item for item in result]
        return result

    method.__name__ = name
    return method


class _Counted(str):
    """A str that adds to ``_CHARGED`` the characters every operation on it reads (whatever the operation is)."""


for _name in dir(str):
    if _name not in _FREE and callable(getattr(str, _name)):
        setattr(_Counted, _name, _wrap(_name))


_PATTERN_CALLS = {"search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
_SUBJECT_AT = {"sub": 1, "subn": 1}  # the string is the second argument of sub and subn, the first of the others


class _PatternProxy:
    """A compiled pattern whose calls charge the characters they read: the subject cut to ``pos:endpos``."""

    def __init__(self, pattern: object) -> None:
        self._pattern = pattern

    def __getattr__(self, name: str) -> object:
        attribute = getattr(self._pattern, name)
        if name not in _PATTERN_CALLS:
            return attribute

        def call(*args: object, **kwargs: object) -> object:
            at = _SUBJECT_AT.get(name, 0)
            subject = args[at] if len(args) > at else kwargs.get("string")
            if isinstance(subject, str):
                bounds = [a for a in args[at + 1:] if isinstance(a, int)] if name in {"search", "match", "fullmatch", "findall", "finditer"} else []
                lo = bounds[0] if bounds else kwargs.get("pos", 0)
                hi = bounds[1] if len(bounds) > 1 else kwargs.get("endpos", len(subject))
                _CHARGED[0] += max(0, min(hi, len(subject)) - max(lo, 0))
            return attribute(*args, **kwargs)

        return call


def _chars_read(text: str, cut: Callable[[str], object] | None = None) -> tuple[int, int]:
    """``(windows, characters read)`` for cutting *text* into windows with *cut* (the parser's by default), counting reads
    by string operations (including ``format``, ``str`` and ``repr``), ``re`` functions, compiled patterns (in every
    loaded module of the parser's package, and any ``re.compile`` made during the call, through a proxy that charges the subject's ``pos:endpos``),
    ``unicodedata`` and ``operator.contains``; an instrument that watches data, not call sites or opcodes.

    Known blind spots. Reads in C that skip the string: an unbound ``str.method(line)`` call, ``bytes(line, encoding)`` and
    ``memoryview``. Patterns this cannot reach: one held in a class attribute, nested more than one level, or closed over
    by a function; the test guards one parser module, not every route to a scan. A pattern call charges the range it is
    given, an upper bound: an anchored ``match(line, start)`` with no ``endpos`` is charged the rest of the line though it
    reads one character, so pass ``endpos`` to a bounded match."""
    import importlib
    import operator
    import re
    import sys
    import unicodedata
    from unittest.mock import patch

    from app.modules.parsers.text import plain_text_parser as parser

    importlib.import_module("app.modules.parsers.text.capped_text")  # loaded, so the walk below sees its patterns

    cut = cut or parser._numbered_windows
    compile_pattern = re.compile

    def unwrap(value: object) -> object:
        return value._pattern if isinstance(value, _PatternProxy) else value

    def counting(function: Callable[..., object]) -> Callable[..., object]:
        def call(*args: object, **kwargs: object) -> object:
            _CHARGED[0] += sum(len(a) for a in (*args, *kwargs.values()) if isinstance(a, _Counted))
            return function(*(unwrap(a) for a in args), **{k: unwrap(v) for k, v in kwargs.items()})

        return call

    def proxied(value: object) -> object:
        """*value* with every compiled pattern in it (itself, or one level inside a dict, list or tuple) behind a proxy."""
        if isinstance(value, re.Pattern):
            return _PatternProxy(value)
        if isinstance(value, dict) and any(isinstance(v, re.Pattern) for v in value.values()):
            return {k: proxied(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)) and any(isinstance(v, re.Pattern) for v in value):
            return type(value)(proxied(v) for v in value)
        return value

    targets = [(re, n) for n in _PATTERN_CALLS]
    targets += [(unicodedata, "normalize"), (unicodedata, "is_normalized"), (operator, "contains")]
    patches = [patch.object(module, name, counting(getattr(module, name))) for module, name in targets]
    patches.append(patch.object(re, "compile", lambda pattern, *a, **k: _PatternProxy(compile_pattern(unwrap(pattern), *a, **k))))
    # The parser's module and every loaded module of its package (``sys.modules``), so a pattern the parser reaches by
    # ``from ...capped_text import _CONTROL_CHARS`` or by attribute is proxied wherever it lives.
    modules = [parser] + [m for name, m in list(sys.modules.items())
                          if name.startswith("app.modules.parsers.text.") and m is not None and m is not parser]
    for module in modules:
        for name, value in list(vars(module).items()):
            replaced = proxied(value)
            if replaced is not value:
                patches.append(patch.object(module, name, replaced))
    for p in patches:
        p.start()
    try:
        cut(_Counted("a\nb\n"))  # warm-up: first calls specialise and cache
        _CHARGED[0] = 0
        windows = cut(_Counted(text))
    finally:
        for p in reversed(patches):
            p.stop()
    return len(windows), _CHARGED[0]


def _growth(cut: Callable[[str], object] | None = None) -> dict[int, float]:
    """Characters read per input character for a line of 25, 50 and 100 windows."""
    from app.modules.parsers.text import plain_text_parser as parser

    per_char = {}
    for windows in (25, 50, 100):
        text = " " * (parser.WINDOW_CHARS * windows) + "x\nnext\n"
        count, read = _chars_read(text, cut)
        assert count > windows
        per_char[windows] = read / len(text)
    return per_char


def test_cutting_a_long_line_reads_it_a_bounded_number_of_times() -> None:
    """Reading the whole line once per window (strip, isspace, a regex, ``in``, ``max``, ``set``, a slice, ``normalize``, a
    loop over its characters) is quadratic: the characters read per character of input grow with the line, and this fails.
    A bounded extra read per window (``x in (x,)``, ``min(len(piece), n)``, ``line.startswith(" ")``) does not."""
    per_char = _growth()
    assert per_char[100] <= per_char[25] * 1.25 + 0.5, per_char


def _each_window(text: str, work: Callable[[str, int], object]) -> list[int]:
    out = []
    for line in _Counted(text).split("\n"):
        for start in range(0, len(line), 4000):
            work(line, start)
            out.append(start)
    return out


def test_the_counter_sees_a_compiled_pattern_that_scans_the_whole_line_per_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pattern compiled at import (a module attribute) or inside the call, and searched over the whole line once per window,
    is quadratic and is caught."""
    import re

    from app.modules.parsers.text import plain_text_parser as parser

    monkeypatch.setattr(parser, "_BLANK", re.compile(r"\S"), raising=False)
    for scan in (
        lambda line, start: parser._BLANK.search(line),
        lambda line, start: re.compile(r"\S").search(line),
        lambda line, start: re.compile(r"\s*\S").match(line, 0, len(line)),
    ):
        grown = _growth(lambda text, scan=scan: _each_window(text, scan))
        assert grown[100] > grown[25] * 1.5, grown


def test_bounded_regex_use_and_prefix_checks_are_not_charged_as_whole_line_scans(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pattern bounded to the window (``pos``/``endpos``, or a window passed alone) and a prefix check read a window each:
    the work stays linear and passes."""
    import re

    from app.modules.parsers.text import plain_text_parser as parser

    monkeypatch.setattr(parser, "_BLANK", re.compile(r"\S"), raising=False)
    for ok in (
        lambda line, start: parser._BLANK.search(line, start, start + 4000),
        lambda line, start: re.compile(r"\S").match(line[start:start + 4000]),
        lambda line, start: parser._BLANK.match(line, start, start + 4000),
        lambda line, start: line.startswith(" "),
        lambda line, start: line.endswith((" ", "x")),
        lambda line, start: f"{line[start:start + 4000]}",
    ):
        flat = _growth(lambda text, ok=ok: _each_window(text, ok))
        assert flat[100] <= flat[25] * 1.25 + 0.5, flat


def test_patterns_kept_in_a_sibling_module_or_a_module_level_dict_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every loaded module of the parser's package, and a dict or tuple of patterns in them, are proxied."""
    import re

    from app.modules.parsers.text import capped_text
    from app.modules.parsers.text import plain_text_parser as parser

    monkeypatch.setattr(parser, "_PATS", {"b": re.compile(r"\S")}, raising=False)
    monkeypatch.setattr(parser, "_TUPLE", (re.compile(r"\S"),), raising=False)
    for scan in (
        lambda line, start: parser._PATS["b"].search(line),
        lambda line, start: parser._TUPLE[0].search(line),
        lambda line, start: capped_text._CONTROL_CHARS.sub("", line),  # the sibling module, not an attribute of the parser
    ):
        grown = _growth(lambda text, scan=scan: _each_window(text, scan))
        assert grown[100] > grown[25] * 1.5, grown


def test_module_functions_accept_a_compiled_pattern_made_under_the_counter() -> None:
    import re

    from app.modules.parsers.text import plain_text_parser as parser

    def cut(text: str) -> list[int]:
        pattern = re.compile(r"\S")
        assert re.search(pattern, "  x") is not None  # a proxy handed to a module function is unwrapped
        assert re.compile(pattern) is not None
        return _each_window(text, lambda line, start: None)

    assert _chars_read(" " * 10 + "x", cut)[0] >= 1
    assert parser is not None


def test_an_f_string_copy_of_the_line_per_window_is_caught() -> None:
    grown = _growth(lambda text: _each_window(text, lambda line, start: f"{line}"))
    assert grown[100] > grown[25] * 1.5, grown


def test_a_trace_and_profile_hook_installed_before_the_counter_is_left_alone_even_when_the_parser_raises() -> None:
    import sys
    from unittest.mock import patch

    from app.modules.parsers.text import plain_text_parser as parser

    def outer_trace(frame: object, event: str, arg: object) -> object:
        return outer_trace

    def outer_profile(frame: object, event: str, arg: object) -> None:
        return None

    before = sys.gettrace(), sys.getprofile()
    sys.settrace(outer_trace)
    sys.setprofile(outer_profile)
    try:
        _chars_read("a\nb\n")
        assert (sys.gettrace(), sys.getprofile()) == (outer_trace, outer_profile)
        with patch.object(parser, "_numbered_windows", side_effect=RuntimeError("boom")), pytest.raises(RuntimeError):
            _chars_read("a\n")
        assert (sys.gettrace(), sys.getprofile()) == (outer_trace, outer_profile)
    finally:
        sys.settrace(before[0])
        sys.setprofile(before[1])
