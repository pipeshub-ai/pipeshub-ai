"""A turn that reads code can cite it (agent loop, from a tool call to the saved answer).

`read_code`, `outline` and the searches register the files they show as citable
records, as a knowledge-graph listing does; after the answer is written, a
retrieved file it names but does not cite is cited. A file the turn never
retrieved, or one the user may not read, is never cited.
"""
from __future__ import annotations

import json
import random
import re
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.code_graph import citations as citation_module
from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph.citations import (
    CODE_FILES_KEY,
    cite_named_code_records,
)
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.utils.chat_helpers import build_record_page_web_url
from app.utils.citations import _extract_record_id_from_url, listing_citation_url
from tests.unit.agents.adapter.conftest import make_context

from .conftest import CONN, ORG, USER, FakeBlobStore, QueryGraphProvider

if TYPE_CHECKING:
    from app.agents.agent_loop.context import AgentContext

pytestmark = pytest.mark.asyncio

FRONTEND = "https://pipeshub.example"
SOURCE = "def target():\n    return 1\n"


class _Graph(QueryGraphProvider):
    async def get_records_by_record_ids(self, record_ids, org_id) -> list[dict]:
        return [
            {"_key": rid, "recordName": rid.replace("rec-", "") + ".py", "recordType": "FILE",
             "origin": "CONNECTOR", "connectorName": "GITHUB", "mimeType": "text/x-python",
             "orgId": org_id, "version": 0}
            for rid in record_ids
        ]


class _Sink:
    async def write(self, event) -> bool:
        return True


def _blobs() -> FakeBlobStore:
    return FakeBlobStore({"v-b": {"block_containers": {"blocks": [{
        "index": 0,
        "code_metadata": {"qualified_name": "function:target", "kind": "function",
                          "start_line": 1, "end_line": 2},
        "data": {"text": SOURCE},
    }], "block_groups": []}}})


def _turn(graph: QueryGraphProvider | None = None) -> tuple[AgentContext, cg.CodeGraph]:
    """A context whose tool state the code-graph toolset shares, as in a real run."""
    config = AsyncMock()
    config.get_config.return_value = {"frontend": {"publicEndpoint": FRONTEND}}
    context = make_context(config_service=config, graph_provider=graph or _Graph(), blob_store=_blobs())
    state = context.tool_state
    state.update(org_id=ORG, user_id=USER, graph_provider=context.graph_provider,
                 blob_store=context.blob_store, config_service=config)
    return context, cg.CodeGraph(state)


async def _call(tool, name: str, **kwargs) -> dict:
    ok, out = await getattr(tool, name)(connector_id=CONN, **kwargs)
    return json.loads(out)


async def _answer(context, text: str) -> dict:
    return await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, agent_output=text, streamed_answer=text, event_sink=_Sink(),
    )


def _cited_paths(result: dict) -> list[str]:
    return [c["metadata"]["recordName"] for c in result["citations"]]


class TestToolsRegisterTheirFiles:
    async def test_read_code_gives_the_file_a_citation_the_answer_can_use(self) -> None:
        context, tool = _turn()
        out = await _call(tool, "read_code", file_path="src/b.py")
        assert "_record_id" not in out
        ref = out["citation_id"]

        result = await _answer(context, f"`target` returns 1 [source]({ref}).")
        assert len(result["citations"]) == 1
        citation = result["citations"][0]
        assert citation["metadata"]["recordId"] == "rec-b"
        assert "src/b.py" in citation["content"] and "1-2" in citation["content"], "path and line span"
        assert "(ref" not in result["answer"]

    async def test_a_symbol_read_carries_its_line_span(self) -> None:
        context, tool = _turn()
        out = await _call(tool, "read_code", file_path="src/b.py", qualified_name="function:target")
        result = await _answer(context, f"It is short [source]({out['citation_id']}).")
        assert "src/b.py" in result["citations"][0]["content"]
        assert "lines 1-5" in result["citations"][0]["content"]

    async def test_outline_and_text_search_matches_get_citation_ids(self) -> None:
        context, tool = _turn()
        outline = await _call(tool, "outline", file_path="src/b.py")
        assert outline["citation_id"]
        found = await _call(tool, "search_code", pattern="target", mode="identifier")
        assert found["matches"] and all(m["citation_id"] for m in found["matches"])
        assert all("_record_id" not in m for m in found["matches"])
        # One record, however many tools showed it, is one citation.
        records = [r for r in context.tool_state["tool_records"] if r["id"] == "rec-b"]
        assert len(records) == 1

    async def test_text_search_cites_the_matched_line(self) -> None:
        context, tool = _turn()
        found = await _call(tool, "search_code", pattern="return 1", mode="text", path="src/")
        match = found["matches"][0]
        result = await _answer(context, f"Found [source]({match['citation_id']}).")
        assert f"lines {match['line']}" in result["citations"][0]["content"]

    async def test_a_file_the_user_may_not_read_gets_no_citation(self) -> None:
        context, tool = _turn(_Graph(deny_records=["rec-b"]))
        out = await _call(tool, "read_code", file_path="src/b.py")
        assert "error" in out and "citation_id" not in out
        assert not context.tool_state.get("tool_records")
        result = await _answer(context, "src/b.py defines target.")
        assert result["citations"] == []


class TestAnswerNamingARetrievedFile:
    async def test_a_named_file_the_answer_did_not_cite_is_cited(self) -> None:
        context, tool = _turn()
        await _call(tool, "read_code", file_path="src/b.py")
        result = await _answer(context, "The function `target` in src/b.py returns 1.")
        assert _cited_paths(result) == ["b.py"]
        assert result["answer"].rstrip().endswith("[1]") or "[1]" in result["answer"]

    async def test_a_file_never_retrieved_is_never_cited(self) -> None:
        context, tool = _turn()
        await _call(tool, "read_code", file_path="src/b.py")
        # src/a.py exists in the graph but the turn never read it; src/ghost.py exists nowhere.
        result = await _answer(context, "src/a.py calls src/b.py; src/ghost.py is related.")
        assert [c["metadata"]["recordId"] for c in result["citations"]] == ["rec-b"]

    async def test_nothing_retrieved_nothing_cited(self) -> None:
        context, _ = _turn()
        result = await _answer(context, "src/b.py defines target.")
        assert result["citations"] == []
        assert result["answer"] == "src/b.py defines target."

    async def test_a_file_the_answer_already_cites_is_not_cited_twice(self) -> None:
        context, tool = _turn()
        out = await _call(tool, "read_code", file_path="src/b.py")
        result = await _answer(context, f"src/b.py defines it [source]({out['citation_id']}).")
        assert len(result["citations"]) == 1


def _recs(*paths: str) -> dict[str, dict[str, str]]:
    """The run's retrieved code files for *paths*: rec-0 at ref1, rec-1 at ref2, ..."""
    return {f"rec-{i}": {"path": p, "ref": f"ref{i + 1}"} for i, p in enumerate(paths)}


CONN2 = "conn-2"




class _TwoConnectors(_Graph):
    """rec-e: a second connector's file at the same path as rec-b (src/b.py)."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.records["rec-e"] = {"_key": "rec-e", "orgId": ORG, "connectorId": CONN2,
                                 "virtualRecordId": "v-b", "recordGroupId": "repo-2"}
        self.record_groups["repo-2"] = {"_key": "repo-2", "orgId": ORG, "connectorId": CONN2,
                                        "groupName": "other/shop"}
        self.code_files["rec-e"] = "src/b.py"


def _only_control_cited(text: str, *paths: str, ref_to_url: dict | None = None) -> None:
    """*text* adds no marker for *paths* while a positive control (a file it does name) is cited.

    The control keeps a "nothing cited" test from passing because the function found nothing at all."""
    out = cite_named_code_records(f"{text}\nSee ctl/dir/ok.py.", _recs(*paths, "ctl/dir/ok.py"), ref_to_url or {})
    assert out == f"{text}\nSee ctl/dir/ok.py. [source](ref{len(paths) + 1})", out


# ---------- permissions ----------

class TestPermissions:
    async def test_P1_revoked_after_read_is_still_cited(self) -> None:
        """Characterises: access is checked at read time only (same as every other citation)."""
        graph = _Graph()
        context, tool = _turn(graph)
        await _call(tool, "read_code", file_path="src/b.py")
        graph.deny_records.add("rec-b")
        result = await _answer(context, "src/b.py defines target.")
        assert [c["metadata"]["recordId"] for c in result["citations"]] == ["rec-b"]

    async def test_P2_same_path_other_connector_denied_never_cited(self) -> None:
        graph = _TwoConnectors(deny_records=["rec-e"])
        context, tool = _turn(graph)
        ok, out = await tool.read_code(connector_id=CONN2, file_path="src/b.py")
        assert "error" in json.loads(out)
        await _call(tool, "read_code", file_path="src/b.py")  # conn-1 copy, readable
        result = await _answer(context, "Both connectors hold src/b.py; it defines target.")
        ids = [c["metadata"]["recordId"] for c in result["citations"]]
        assert "rec-e" not in ids and ids == ["rec-b"]

    async def test_P3_denied_record_path_named_cites_nothing_when_only_denied_was_tried(self) -> None:
        graph = _TwoConnectors(deny_records=["rec-e"])
        context, tool = _turn(graph)
        await tool.read_code(connector_id=CONN2, file_path="src/b.py")
        await tool.outline(connector_id=CONN2, file_path="src/b.py")
        await tool.search_code(connector_id=CONN2, pattern="target", mode="identifier")
        result = await _answer(context, "src/b.py in other/shop defines target.")
        assert result["citations"] == []
        assert not context.tool_state.get("tool_records")

    @pytest.mark.parametrize("mode,kw", [
        ("text", {"path": "src/"}), ("regex", {"path": "src/"}), ("identifier", {}),
    ])
    async def test_P4_search_over_mixed_permissions_registers_only_readable(self, mode, kw) -> None:
        # rec-a and rec-b both hold a match for "t"; rec-b denied.
        graph = _Graph(deny_records=["rec-b"])
        context, tool = _turn(graph)
        pattern = {"text": "return 1", "regex": r"return\s+1", "identifier": "target"}[mode]
        await tool.search_code(connector_id=CONN, pattern=pattern, mode=mode, **kw)
        ids = {r["id"] for r in context.tool_state.get("tool_records") or []}
        assert "rec-b" not in ids
        result = await _answer(context, "src/b.py and src/a.py.")
        assert all(c["metadata"]["recordId"] != "rec-b" for c in result["citations"])

    async def test_P6_second_user_without_access_registers_nothing(self) -> None:
        graph = _Graph(allow_user="someone-else")
        context, tool = _turn(graph)
        for name, kw in [("read_code", {"file_path": "src/b.py"}), ("outline", {"file_path": "src/b.py"}),
                         ("search_code", {"pattern": "target", "mode": "identifier"}),
                         ("search_code", {"pattern": "return 1", "mode": "text", "path": "src/"})]:
            await getattr(tool, name)(connector_id=CONN, **kw)
        assert not context.tool_state.get("tool_records")
        result = await _answer(context, "src/b.py defines target.")
        assert result["citations"] == []

    async def test_P7_other_org_registers_nothing(self) -> None:
        context, tool = _turn()
        context.tool_state["org_id"] = "org-OTHER"
        tool = type(tool)(context.tool_state)
        await tool.read_code(connector_id=CONN, file_path="src/b.py")
        await tool.search_code(connector_id=CONN, pattern="target", mode="identifier")
        assert not context.tool_state.get("tool_records")


# ---------- after-answer matching ----------

class TestMatching:
    def test_M1_tilde_fence_is_code(self) -> None:
        _only_control_cited("~~~\nsrc/b.py\n~~~\nNothing else.", "src/b.py")

    def test_M2_indented_code_block_is_code(self) -> None:
        _only_control_cited("Run:\n\n    python src/b.py\n\nDone.", "src/b.py")

    def test_M3_quoted_error_cites_on_quote_line(self) -> None:
        text = '> File "src/b.py", line 2, in target'
        out = cite_named_code_records(text, _recs("src/b.py"), {})
        assert out.endswith("[source](ref1)")

    def test_M4_prefix_of_another_path_not_cited(self) -> None:
        for text in ("See src/b.pyc.", "See src/b.py.bak.", "See src/b.py/x.", "See src/b.py-old."):
            _only_control_cited(text, "src/b.py")
        _only_control_cited("See src/b.", "src/b.py")

    def test_M5_path_is_prefix_name_of_record(self) -> None:
        # record src/b with no extension; answer names src/b.py
        _only_control_cited("See src/b.py.", "src/b")

    def test_M6_windows_separators_are_normalised(self) -> None:
        assert "[source](ref1)" in cite_named_code_records(r"See src\b.py.", _recs("src/b.py"), {})
        _only_control_cited(r"See lib\src\b.py.", "src/b.py")

    def test_M6b_mixed_separator_longer_path(self) -> None:
        _only_control_cited(r"See lib\src/b.py.", "src/b.py")

    def test_M7_bare_name_never(self) -> None:
        for text in ("b.py", "`b.py`", "see b.py:3", "**b.py**"):
            _only_control_cited(text, "src/b.py")

    @pytest.mark.parametrize("cite", ["[source](ref1)", "[1](ref1)", "[src/b.py](ref1)"])
    def test_M8_already_cited_by_ref(self, cite) -> None:
        _only_control_cited(f"src/b.py {cite}", "src/b.py")

    def test_M9_cited_by_listing_url_of_same_record(self) -> None:
        url = listing_citation_url(build_record_page_web_url(FRONTEND, "rec-0"))
        assert _extract_record_id_from_url(url) == "rec-0"
        _only_control_cited("src/b.py [source](ref7)", "src/b.py", ref_to_url={"ref7": url})

    def test_M10_cited_by_block_preview_url_of_same_record(self) -> None:
        url = f"{FRONTEND}/record/rec-0/preview#blockIndex=3"
        _only_control_cited("src/b.py [source](ref7)", "src/b.py", ref_to_url={"ref7": url})

    def test_M11_marker_goes_once_per_record_first_line_only(self) -> None:
        text = "src/b.py one\nsrc/b.py two"
        out = cite_named_code_records(text, _recs("src/b.py"), {})
        assert out == "src/b.py one [source](ref1)\nsrc/b.py two"

    def test_M12_relative_and_url_forms(self) -> None:
        recs = _recs("src/b.py")
        assert "[source](ref1)" in cite_named_code_records("./src/b.py", recs, {})
        assert "[source](ref1)" in cite_named_code_records("src/b.py:12", recs, {})
        assert "[source](ref1)" in cite_named_code_records("src/b.py#L3", recs, {})
        # `x/src/b.py` is a longer path than the file's, so a URL's path segment does not name it. (A
        # code-search link that ends `:net/base/a.cc` does name its file and is cited: see F4.)
        _only_control_cited("[b](https://x/src/b.py)", "src/b.py")

    def test_M13_table_row_marker_inside_last_cell(self) -> None:
        text = "| file | what |\n|---|---|\n| src/b.py | target |"
        out = cite_named_code_records(text, _recs("src/b.py"), {})
        last = out.split("\n")[-1]
        # A marker after the row's closing pipe is outside every cell.
        assert last == "| src/b.py | target [source](ref1) |", last

    def test_M14_hard_line_break_kept(self) -> None:
        text = "src/b.py defines it  \nnext line"
        out = cite_named_code_records(text, _recs("src/b.py"), {})
        assert out == "src/b.py defines it [source](ref1)  \nnext line"

    def test_M15_short_two_component_tail_of_a_different_package(self) -> None:
        # The turn read pkg_a/src/index.ts; the answer talks about pkg_b's src/index.ts.
        _only_control_cited("In pkg_b, `src/index.ts` exports run.", "pkg_a/src/index.ts")

    def test_M16_four_backtick_fence_with_inner_triple(self) -> None:
        text = "````md\n```\n````\nsrc/b.py here"
        out = cite_named_code_records(text, _recs("src/b.py"), {})
        assert out.endswith("[source](ref1)")

    def test_M17_tiny_url_form_counts_as_cited(self) -> None:
        _only_control_cited("src/b.py [source](https://ref1.xyz)", "src/b.py")

    def test_M18_fresh_seed_fuzz_cites_only_full_paths_and_unique_long_tails(self) -> None:
        seed = time.time_ns()
        rng = random.Random(seed)
        words = ["base", "net", "ui", "a", "b", "core", "x-y", "z_1", "memory"]
        cited = 0
        for _ in range(3000):
            regs = ["/".join(rng.choice(words) for _ in range(rng.randint(1, 5))) + rng.choice([".h", ".cc", ""])
                    for _ in range(rng.randint(1, 3))]
            other = "/".join(rng.choice(words) for _ in range(rng.randint(1, 5))) + rng.choice([".h", ".cc", ""])
            if rng.random() < 0.6:  # often name a real file, whole or by a tail of it
                parts = rng.choice(regs).split("/")
                other = "/".join(parts[rng.randint(0, len(parts) - 1):])
            files = _recs(*regs)
            out = cite_named_code_records(f"See {other} now.", files, {})
            for info in files.values():
                if f"[source]({info['ref']})" not in out:
                    continue
                cited += 1
                path = info["path"]
                ends = [r for r in set(regs) if r == other or r.endswith("/" + other)]
                assert other == path or (other.count("/") >= 2 and path.endswith("/" + other) and ends == [path]), (
                    seed, regs, other)
        assert cited > 100, "the fuzz must exercise the citing branch"


class TestEndToEnd:
    async def test_E1_bare_ref_forms_not_doubled(self) -> None:
        for form in ("[{r}]", "{r}", "【{r}】", "[source]({r})"):
            context, tool = _turn()
            out = await _call(tool, "read_code", file_path="src/b.py")
            ref = out["citation_id"]
            result = await _answer(context, f"src/b.py defines it {form.format(r=ref)}.")
            assert len(result["citations"]) == 1, form
            assert result["answer"].count("[1]") == 1, (form, result["answer"])

    async def test_E2_tiny_url_form_not_doubled(self) -> None:
        context, tool = _turn()
        out = await _call(tool, "read_code", file_path="src/b.py")
        ref = out["citation_id"]
        result = await _answer(context, f"src/b.py defines it [source](https://{ref}.xyz).")
        assert len(result["citations"]) == 1
        assert result["answer"].count("[1]") == 1, result["answer"]

    async def test_E3_answer_marker_format_resolves(self) -> None:
        context, tool = _turn()
        await _call(tool, "read_code", file_path="src/b.py")
        result = await _answer(context, "The function in src/b.py returns 1.")
        assert "[1]" in result["answer"] and "(ref" not in result["answer"]
        assert result["citations"][0]["metadata"]["recordId"] == "rec-b"

    async def test_E4_two_readable_copies_same_path(self) -> None:
        graph = _TwoConnectors()
        context, tool = _turn(graph)
        await tool.read_code(connector_id=CONN2, file_path="src/b.py")
        await _call(tool, "read_code", file_path="src/b.py")
        result = await _answer(context, "src/b.py defines target.")
        # Two readable files at one path: the path names both, so both are cited, once each.
        ids = sorted(c["metadata"]["recordId"] for c in result["citations"])
        assert ids == ["rec-b", "rec-e"]

    async def test_E5_listing_after_code_read_keeps_code_marker(self) -> None:
        from app.agents.actions.knowledge_graph.listing_citations import (
            cite_listed_records,
        )
        context, tool = _turn()
        await _call(tool, "read_code", file_path="src/b.py")
        await cite_listed_records(context.tool_state, context.graph_provider, ORG, {"rec-b": "Created x"})
        result = await _answer(context, "src/b.py defines target.")
        assert [c["metadata"]["recordId"] for c in result["citations"]] == ["rec-b"]


class _CountingRegex:
    """A compiled pattern that counts each call, so a test can bound the work without a clock."""

    def __init__(self, pattern: re.Pattern[str], calls: list[str]) -> None:
        self._pattern, self._calls = pattern, calls

    def __getattr__(self, name: str) -> object:
        attr = getattr(self._pattern, name)
        if not callable(attr):
            return attr

        def counted(*args: object, **kwargs: object) -> object:
            self._calls.append(name)
            return attr(*args, **kwargs)
        return counted


class _CountingDict(dict):
    """A dict that counts lookups (`get`) apart from scans (anything that walks or tests its keys)."""

    def __init__(self, data: dict, gets: list[str], scans: list[str]) -> None:
        super().__init__(data)
        self._gets, self._scans = gets, scans

    def get(self, key: object, default: object = None) -> object:
        self._gets.append(key)
        return super().get(key, default)

    def _scan(self, name: str) -> None:
        self._scans.append(name)

    def __iter__(self) -> object:
        self._scan("iter")
        return super().__iter__()

    def __contains__(self, key: object) -> bool:
        self._scan("contains")
        return super().__contains__(key)

    def __len__(self) -> int:
        self._scan("len")
        return super().__len__()

    def keys(self) -> object:
        self._scan("keys")
        return super().keys()

    def values(self) -> object:
        self._scan("values")
        return super().values()

    def items(self) -> object:
        self._scan("items")
        return super().items()


class _CountingRe:
    """The `re` module as `citations.py` sees it, counting each module-level call."""

    def __init__(self, calls: list[str]) -> None:
        self._calls = calls

    def __getattr__(self, name: str) -> object:
        attr = getattr(re, name)
        if name == "escape" or not callable(attr):
            return attr

        def counted(*args: object, **kwargs: object) -> object:
            self._calls.append(f"re.{name}")
            return attr(*args, **kwargs)
        return counted


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str], list[str]]:
    """``(regex calls, path lookups, key scans)`` the after-answer pass makes: its work, counted not timed.

    A scan is anything that walks or tests a lookup table's keys (`in`, iteration, `len`, `items`...); the
    pass must make none, because a scan per line is records x lines."""
    calls: list[str] = []
    gets: list[str] = []
    scans: list[str] = []
    monkeypatch.setattr(citation_module, "re", _CountingRe(calls))
    for name in ("_PATH_TOKEN", "_REF_TOKEN", "_FENCE", "_LIST_ITEM"):
        monkeypatch.setattr(citation_module, name, _CountingRegex(getattr(citation_module, name), calls))
    real = citation_module._lookup
    monkeypatch.setattr(citation_module, "_lookup", lambda files: tuple(_CountingDict(d, gets, scans) for d in real(files)))
    return calls, gets, scans


class TestWork:
    """The pass reads each line once and looks tokens up in a dict: work grows with the text, never with
    records x lines (a per-record, per-line regex scan did, and held the event loop for seconds)."""

    # Small on purpose: a regression that scans per record and line must fail on its counts, fast,
    # not on a timeout.
    LINES = 100

    def _run(
        self, work: tuple[list[str], list[str], list[str]], n_records: int, answer: str,
    ) -> tuple[int, int, str, int]:
        calls, gets, scans = work
        calls.clear()
        gets.clear()
        scans.clear()
        files = _recs(*[f"pkg{i}/mod/sub/dir/file_{i}.py" for i in range(n_records)])
        out = cite_named_code_records(answer, files, {})
        return len(calls), len(gets), out, len(scans)

    def test_regex_calls_and_lookups_do_not_depend_on_the_number_of_records(self, work) -> None:
        answer = "\n".join(f"Line {n}: prose, a/b and pkg{n % 5}/mod/sub/dir/file_{n % 5}.py." for n in range(self.LINES))
        few = self._run(work, 5, answer)
        many = self._run(work, 100, answer)
        assert few[2].count("[source]") == many[2].count("[source]") == 5
        assert few[:2] == many[:2], (few[:2], many[:2])
        assert few[3] == many[3] == 0, (few[3], many[3])

    def test_work_is_bounded_per_line_and_per_token(self, work) -> None:
        answer = "\n".join(f"Line {n}: prose, a/b and pkg{n % 5}/mod/sub/dir/file_{n % 5}.py." for n in range(self.LINES))
        calls, lookups, out, scans = self._run(work, 100, answer)
        assert scans == 0, scans
        assert out.count("[source]") == 5
        # Per line: a fence test, a list-item test, a reference scan, a token scan.
        assert calls <= 4 * self.LINES + 4, calls
        # At most two dict lookups (full path, tail) per path-like token, and nothing per record.
        tokens = sum(len(re.findall(r"[\w.+\-]+(?:/[\w.+\-]+)*", line)) for line in answer.split("\n"))
        assert lookups <= 2 * tokens, (lookups, tokens)

    def test_doubling_the_text_doubles_the_work(self, work) -> None:
        one = "\n".join(f"Line {n}: see pkg1/mod/sub/dir/file_1.py or a/b." for n in range(self.LINES))
        a = self._run(work, 100, one)
        b = self._run(work, 100, one + "\n" + one)
        assert b[0] <= 2 * a[0] + 4 and b[1] <= 2 * a[1] + 4 and a[3] == b[3] == 0

    def test_a_pass_with_nothing_to_cite_is_done_before_it_reads_a_line(self, work) -> None:
        calls, gets, scans = work
        files = _recs("src/b.py")
        assert cite_named_code_records("src/b.py [source](ref1)", files, {}) == "src/b.py [source](ref1)"
        assert gets == [] and scans == []


class TestMatchingRules:
    def test_a_tail_of_three_components_names_the_file(self) -> None:
        records = _recs("chrome/base/memory/ref_counted.h")
        assert "[source](ref1)" in cite_named_code_records("See base/memory/ref_counted.h.", records, {})
        assert "[source](ref1)" in cite_named_code_records("See chrome/base/memory/ref_counted.h.", records, {})

    def test_a_tail_two_retrieved_files_end_in_names_neither(self) -> None:
        records = _recs("a/base/memory/x.h", "b/base/memory/x.h")
        assert cite_named_code_records("See base/memory/x.h.", records, {}) == "See base/memory/x.h."
        out = cite_named_code_records("See a/base/memory/x.h.", records, {})
        assert out == "See a/base/memory/x.h. [source](ref1)"

    def test_the_marker_goes_in_the_cell_that_names_the_file(self) -> None:
        out = cite_named_code_records("| File | Role |\n|---|---|\n| src/b.py | core |", _recs("src/b.py"), {})
        assert out.split("\n")[-1] == "| src/b.py | core [source](ref1) |"

    def test_an_indented_list_item_is_prose_not_code(self) -> None:
        text = "- Files:\n    - src/b.py defines it"
        assert cite_named_code_records(text, _recs("src/b.py"), {}).endswith("[source](ref1)")

    def test_a_record_that_left_tool_records_is_not_cited(self) -> None:
        assert cite_named_code_records("src/b.py", _recs("src/b.py"), {}, records=[]) == "src/b.py"
        assert cite_named_code_records("src/b.py", _recs("src/b.py"), {}, records=[{"id": "rec-0"}]).endswith(
            "[source](ref1)")


def _retrieved(*paths: str) -> dict[str, dict[str, str]]:
    """Retrieved files with refs from ref40 up, so a ref number in prose is not the first one."""
    return {f"id-{i}": {"path": p, "ref": f"ref{40 + i}"} for i, p in enumerate(paths)}


# ---------- run state scope ----------

class TestRunState:
    async def test_R1_files_read_in_one_turn_are_not_cited_in_another(self) -> None:
        ctx_a, tool_a = _turn()
        await _call(tool_a, "read_code", file_path="src/b.py")
        ctx_b, _ = _turn()
        assert not ctx_b.tool_state.get(CODE_FILES_KEY)
        result = await _answer(ctx_b, "src/b.py defines target.")
        assert result["citations"] == []

    async def test_R2_second_user_turn_after_first_user_read_cites_nothing(self) -> None:
        ctx_a, tool_a = _turn()
        await _call(tool_a, "read_code", file_path="src/b.py")
        ctx_b, tool_b = _turn(_Graph(allow_user="nobody"))
        await tool_b.read_code(connector_id="conn-1", file_path="src/b.py")
        assert not ctx_b.tool_state.get(CODE_FILES_KEY)
        result = await _answer(ctx_b, "src/b.py defines target.")
        assert result["citations"] == []

    async def test_R3_record_dropped_from_tool_records_is_not_cited(self) -> None:
        ctx, tool = _turn()
        await _call(tool, "read_code", file_path="src/b.py")
        assert "rec-b" in ctx.tool_state[CODE_FILES_KEY]
        ctx.tool_state["tool_records"] = [r for r in ctx.tool_state["tool_records"] if r.get("id") != "rec-b"]
        result = await _answer(ctx, "src/b.py defines target.")
        assert result["citations"] == []

    async def test_R4_injected_entry_without_tool_record_is_not_cited(self) -> None:
        """Only an entry whose record is also in tool_records can be cited."""
        ctx, _ = _turn()
        ctx.tool_state[CODE_FILES_KEY] = {"rec-a": {"path": "src/a.py", "ref": "ref1"}}
        result = await _answer(ctx, "src/a.py calls target.")
        assert result["citations"] == []

    async def test_R5_denied_read_leaves_no_run_state(self) -> None:
        ctx, tool = _turn(_Graph(deny_records=["rec-b"]))
        for name, kw in [("read_code", {"file_path": "src/b.py"}), ("outline", {"file_path": "src/b.py"}),
                         ("search_code", {"pattern": "target", "mode": "identifier"}),
                         ("search_code", {"pattern": "return 1", "mode": "text", "path": "src/"})]:
            await getattr(tool, name)(connector_id="conn-1", **kw)
        assert "rec-b" not in (ctx.tool_state.get(CODE_FILES_KEY) or {})


# ---------- fresh matcher inputs ----------

class TestFreshInputs:
    def test_F1_crlf_answer(self) -> None:
        text = "See third_party/blink/core/dom/node.cc here.\r\nNext."
        out = cite_named_code_records(text, _retrieved("third_party/blink/core/dom/node.cc"), {})
        assert "[source](ref40)" in out and out.count("\n") == 1

    def test_F2_fence_with_info_string_and_crlf(self) -> None:
        text = "```cpp\r\nchrome/browser/ui/a.cc\r\n```\r\nDone."
        assert cite_named_code_records(text, _retrieved("chrome/browser/ui/a.cc"), {}) == text

    def test_F3_two_files_one_line_each_cited_once(self) -> None:
        text = "net/base/a.cc calls net/base/b.cc, and net/base/a.cc again."
        out = cite_named_code_records(text, _retrieved("net/base/a.cc", "net/base/b.cc"), {})
        assert out.count("[source](ref40)") == 1 and out.count("[source](ref41)") == 1

    def test_F4_path_in_a_code_search_link_still_names_the_file(self) -> None:
        text = "[here](https://source.chromium.org/chromium/src/+/main:net/base/a.cc)"
        out = cite_named_code_records(text, _retrieved("net/base/a.cc"), {})
        assert out == f"{text} [source](ref40)"

    def test_F5_longer_tree_with_same_3_tail_cites_the_read_file(self) -> None:
        """Residual named in the handoff: an unread file whose path is a 3+ tail of a read one."""
        text = "Top-level base/memory/x.h differs."
        out = cite_named_code_records(text, _retrieved("third_party/base/memory/x.h"), {})
        assert out.endswith("[source](ref40)")  # accepted: cited is still a file the turn read

    def test_F6_ref_like_file_name_suppresses_only_that_ref(self) -> None:
        text = "net/base/a.cc includes ref40.h"
        out = cite_named_code_records(text, _retrieved("net/base/a.cc"), {})
        assert out == text  # accepted under-cite: `ref40.h` reads as a citation of ref40

    def test_F7_uppercase_and_plus_paths(self) -> None:
        # Paths are case-sensitive (the indexed systems are): another case is another file.
        assert cite_named_code_records("See NET/base/a.cc", _retrieved("net/base/a.cc"), {}) == "See NET/base/a.cc"
        out = cite_named_code_records("See third_party/c++/v1/vector.h", _retrieved("third_party/c++/v1/vector.h"), {})
        assert out == "See third_party/c++/v1/vector.h [source](ref40)"


class TestFileCountedWork:
    def test_F9_every_file_named_stays_one_pass(self, work) -> None:
        calls, gets, scans = work
        files = _retrieved(*[f"chrome/browser/mod_{i}/sub/file_{i}.cc" for i in range(60)])
        answer = "\n".join(
            f"Line {n}: chrome/browser/mod_{n % 60}/sub/file_{n % 60}.cc and mod/sub/x.cc" for n in range(300))
        out = cite_named_code_records(answer, files, {})
        assert out.count("[source]") == 60
        tokens = sum(len(re.findall(r"[\w.+\-]+(?:/[\w.+\-]+)*", line)) for line in answer.split("\n"))
        assert len(calls) <= 4 * 300 + 4 and len(gets) <= 2 * tokens and scans == []
