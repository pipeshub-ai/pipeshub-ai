"""search_code's line matching is bounded in time, and says when it gave up."""
import re
from types import SimpleNamespace

import pytest

from app.agents.actions.code_graph import search
from app.agents.actions.code_graph.results import with_completeness
from app.utils.grep_lines import LINE_MATCH_TIMEOUT_SECS, MAX_LINE_TIMEOUTS

from .conftest import CONN, ORG, USER, FakeBlobStore, QueryGraphProvider
from .test_search_without_path import FakeLexical


def _blobs(text: str) -> FakeBlobStore:
    return FakeBlobStore({"v-b": {"block_containers": {"block_groups": [], "blocks": [
        {"index": 0, "data": {"text": text},
         "code_metadata": {"qualified_name": "function:f", "kind": "function", "start_line": 1,
                           "end_line": text.count("\n") + 1}}]}}})


async def _search(text: str, pattern: str, **kwargs: object) -> dict:
    return await search.search_code_impl(
        graph_provider=QueryGraphProvider(), blob_store=_blobs(text), connector_id=CONN, org_id=ORG, user_id=USER,
        pattern=pattern, **{"mode": "regex", "path": "src/b.py", **kwargs})


class SlowPattern:
    """Every line holding ``slow`` runs into its time limit; a line holding ``hit`` matches."""

    pattern = "hit"

    def __init__(self) -> None:
        self.calls: list[tuple[str, float, bool]] = []

    def search(self, text: str, *, timeout: float, concurrent: bool = False) -> bool:
        self.calls.append((text, timeout, concurrent))
        if "slow" in text:
            raise TimeoutError
        return "hit" in text


def _lines(*texts: str) -> search._Lines:
    return search._Lines(enumerate(texts, 1))


async def test_a_costly_regex_the_shape_check_lets_through_is_cut_short_and_says_so() -> None:
    # Overlapping alternatives under a repeat: exponential in the run of word characters. The run is short enough
    # that a matcher without a time limit still ends, so this fails there instead of hanging the suite.
    pattern = r"(\w|\w\w){1,60}[!?]"
    assert not search._NESTED_QUANTIFIER.search(pattern)
    out = with_completeness(await _search("hit!\n" + "a" * 34, pattern))
    assert [m["line"] for m in out["matches"]] == [1]  # what was found stays
    assert out["truncated"] is True and out["complete"] is False
    assert "took too long" in out["note"]


async def test_a_cut_short_search_without_a_path_is_not_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search, "_line_matcher", lambda _pattern: SlowPattern())
    out = await _search("hit\nslow", "hit", mode="text", path=None, retrieval_service=FakeLexical())
    assert [m["line"] for m in out["matches"]] == [1]
    assert out["complete"] is False and out["truncated"] is True and "took too long" in out["note"]


@pytest.mark.parametrize("path", ["src/b.py", None])
@pytest.mark.parametrize(("text", "cut_short"), [("slow", True), ("other", False)])
async def test_a_name_whose_text_search_was_cut_short_is_not_reported_as_absent(
    monkeypatch: pytest.MonkeyPatch, path: str | None, text: str, cut_short: bool,
) -> None:
    monkeypatch.setattr(search, "_line_matcher", lambda _pattern: SlowPattern())
    out = with_completeness(await _search(text, "hit", mode="identifier", path=path, retrieval_service=FakeLexical()))
    assert out["mode"] == "identifier" and out["matches"] == [] and "No definition" in out["hint"]
    assert out["complete"] is not cut_short and out["truncated"] is cut_short
    assert ("took too long" in out.get("note", "")) is cut_short


def test_the_scan_stops_after_a_few_slow_lines_and_searches_them_without_the_gil() -> None:
    pattern = SlowPattern()
    loaded = [("a", _lines("hit", "slow", "hit")), ("b", _lines(*["slow"] * 50)), ("c", _lines("hit"))]
    found, _sources, searched, complete = search._match_lines(
        pattern, {"a": "a.py", "b": "b.py", "c": "c.py"}, set(), loaded)
    assert [(key, match["line"]) for key, match in found] == [("a", 1), ("a", 3)]
    assert (searched, complete) == (2, False)
    assert all(timeout <= LINE_MATCH_TIMEOUT_SECS for _text, timeout, _concurrent in pattern.calls)
    assert sum(concurrent for _text, _timeout, concurrent in pattern.calls) == MAX_LINE_TIMEOUTS


def test_the_scan_stops_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lines that each stay inside their own limit still add up."""
    monkeypatch.setattr(search, "_MATCH_SECS", 0.0)
    pattern = SlowPattern()
    found, _sources, _searched, complete = search._match_lines(pattern, {"a": "a.py"}, set(), [("a", _lines("hit"))])
    assert (found, complete, pattern.calls) == ([], False, [])


@pytest.mark.parametrize(("lines_in_time", "files"), [(1, 1), (2, 2)])
def test_a_file_the_deadline_left_unread_is_not_counted_as_searched(
    monkeypatch: pytest.MonkeyPatch, lines_in_time: int, files: int,
) -> None:
    # Read once for the deadline, then once a line.
    clock = iter([0.0] * (1 + lines_in_time) + [search._MATCH_SECS + 1])
    monkeypatch.setattr(search, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    found, _sources, searched, complete = search._match_lines(
        SlowPattern(), {"a": "a.py", "b": "b.py"}, set(), [("a", _lines("hit")), ("b", _lines("hit", "hit"))])
    assert (len(found), searched, complete) == (lines_in_time, files, False)


@pytest.mark.parametrize("pattern", [
    'f"{e}"', r"f\"{e}\"", "x{s}", "{e<=1}", "a{}", "a{,x}", "[{e}]+", r"[\]{]e}", "[]{e]+}", "o{2}", "o{1,}", "o{,2}k",
    r"\N{QUOTATION MARK}{e}", r"\{e}", "(?i)F\"{E}", "(?# [)a{e}[]]", r"\(?#[{]e}",
])
def test_a_pattern_finds_what_re_finds(pattern: str) -> None:
    """``regex`` reads ``"{e}`` as a fuzzy match; a brace in a code search is text."""
    texts = ['log(f"{e}")', 'log(f"")', "x{s}", "x", "xs", "{e<=1}", "a{}", "a{,x}", "a", "e", "{", "]e}", "book", "ok", "k",
             "a]", "a{e}]", "(#{e}"]
    matcher = search._line_matcher(pattern)
    assert [(m.span() if (m := matcher.search(t)) else None) for t in texts] == [
        (m.span() if (m := re.search(pattern, t)) else None) for t in texts]


@pytest.mark.parametrize("pattern", [
    "(?x)# (?#\na{1, 20}(?# end)", "(?x)# [\na{e}]", "(?ix) a", "b|(?x: a )", "(?x-i:a)",
])
async def test_a_verbose_regex_is_refused(pattern: str) -> None:
    """Its comments and spaces are read by other rules, so a brace in it could mean something else than in ``re``."""
    re.compile(pattern)
    assert "verbose mode" in (await _search("a", pattern))["error"]


@pytest.mark.parametrize("pattern", [r"\(\?x\)", "[(?x)]+", r"(?#(?x)\(", "(?i-x:X)"])
async def test_a_regex_that_only_looks_verbose_is_searched(pattern: str) -> None:
    out = await _search('re.compile("(?x)")', pattern)
    assert [m["line"] for m in out["matches"]] == [1]


@pytest.mark.parametrize("pattern", [
    "a{10000000}", "a{10000000,}", "a{0,10000000}?", "(?:(?:a{100}){100}){100}", "(?=(b|a{10000000}))", "a{99999999999}",
])
async def test_a_regex_with_huge_repeat_counts_is_refused_before_it_is_compiled(
    monkeypatch: pytest.MonkeyPatch, pattern: str,
) -> None:
    def compiled(_pattern: str) -> None:
        raise AssertionError("compiled")

    monkeypatch.setattr(search, "_line_matcher", compiled)
    assert "repeat counts are too large" in (await _search("a", pattern))["error"]


async def test_a_regex_with_ordinary_repeat_counts_is_searched() -> None:
    out = await _search("foo(bar)\nother", r"fo{1,2}.{0,300}(?:b[a-z]{1,40}){1,20}\)")
    assert [m["line"] for m in out["matches"]] == [1]


async def test_an_invalid_regex_is_still_refused() -> None:
    assert (await _search("x", "(a"))["error"].startswith("invalid regex: ")
    assert (await _search("x", r"\p{L}"))["error"].startswith("invalid regex: ")
