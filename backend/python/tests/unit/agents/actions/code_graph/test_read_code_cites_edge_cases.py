"""Edge cases of `read_code` minting Citation IDs (refN) for what it read."""
import json
import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.knowledge_graph.listing_citations import (
    LISTING_CITATIONS_OFF_KEY,
)
from app.utils.chat_helpers import CitationRefMapper
from app.utils.citations import (
    LISTED_FACTS_KEY,
    RECORD_PAGE_LISTED_FACTS,
    normalize_citations_and_chunks_for_agent,
)
from tests.support.log_capture import failure_line

FRONTEND = "https://app.example"


class _Graph:
    """Returns a record doc for each id it knows; records every lookup."""

    def __init__(self, known: set[str] | None = None, *, fail: bool = False) -> None:
        self.known = known
        self.fail = fail
        self.calls: list[tuple[list[str], str]] = []

    async def get_records_by_record_ids(self, ids: list[str], org_id: str) -> list[dict]:
        self.calls.append((list(ids), org_id))
        if self.fail:
            raise RuntimeError("graph down")
        return [
            {"_key": rid, "recordName": f"{rid}.py", "recordType": "FILE", "connectorName": "GITHUB", "connectorId": "gh-1"}
            for rid in ids if self.known is None or rid in self.known
        ]


def _config() -> AsyncMock:
    config = AsyncMock()
    config.get_config.return_value = {"frontend": {"publicEndpoint": FRONTEND}}
    return config


Run = Callable[..., Awaitable[dict]]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> tuple[dict, Run]:
    from app.models.entities import remember_app_types

    remember_app_types({"gh-1": "GitHub"})      # the records' app, as the store holds it
    graph = _Graph()
    state: dict = {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": graph,
        "blob_store": object(), "config_service": _config(),
    }
    instance = cg.CodeGraph(state)

    async def _no_names(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(
        "app.agents.actions.knowledge_graph.listing_citations.attach_connector_instance_names", _no_names,
    )

    async def run(impl_result: dict, file_path: str = "a/b.py", **kwargs: object) -> dict:
        async def fake_impl(**_: object) -> dict:
            return dict(impl_result)

        monkeypatch.setattr(cg, "read_code_impl", fake_impl)
        _, out = await instance.read_code(connector_id="conn-1", file_path=file_path, **kwargs)
        return json.loads(out)

    state["_graph"] = graph
    state["_instance"] = instance
    return state, run


def _read(path: str, rid: str, *spans: tuple[int, int], **extra: object) -> dict:
    blocks = [{"start_line": s, "end_line": e, "code": "x"} for s, e in spans]
    return {"file_path": path, "truncated": False, "blocks": blocks, "_record_id": rid, **extra}


def _answer(text: str, state: dict) -> list[dict]:
    mapper = state["citation_ref_mapper"]
    _, citations = normalize_citations_and_chunks_for_agent(
        text, [], records=state["tool_records"], ref_to_url=mapper.ref_to_url,
    )
    return citations


@pytest.mark.asyncio
async def test_an_error_read_mints_nothing_and_skips_the_graph(env) -> None:
    """An error read (even one carrying a record id) mints no ref and costs no graph read."""
    state, run = env
    out = await run({"error": "No stored content for symbol 'x'", "_record_id": "rec-1"})
    assert "cite" not in out and "cite_note" not in out
    assert not state.get("tool_records")
    assert state["_graph"].calls == []


@pytest.mark.asyncio
async def test_a_denied_or_missing_record_mints_nothing(env) -> None:
    """A denied/missing read (impl returns the miss payload, no record id) mints no ref."""
    state, run = env
    out = await run({"error": "No indexed code at 'secret.py'"}, file_path="secret.py")
    assert "cite" not in out
    assert state["_graph"].calls == []
    assert state.get("citation_ref_mapper") is None


@pytest.mark.asyncio
async def test_a_record_deleted_before_citing_keeps_the_read_without_a_ref(env) -> None:
    """A record the graph no longer returns gets no ref, and the read still comes back."""
    state, run = env
    state["_graph"].known = set()
    out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert out["blocks"][0]["code"] == "x"
    assert "cite" not in out
    assert not state.get("tool_records")


@pytest.mark.asyncio
async def test_another_record_the_graph_returns_is_not_cited(env) -> None:
    """Only the record read is cited, never another id the graph happens to return."""
    state, run = env
    graph = state["_graph"]

    async def other(ids: list[str], org_id: str) -> list[dict]:
        return [{"_key": "rec-other", "recordName": "x"}]

    graph.get_records_by_record_ids = other
    out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert "cite" not in out
    assert not state.get("tool_records")


@pytest.mark.asyncio
async def test_a_graph_failure_keeps_the_read(env) -> None:
    """A failing record lookup returns the read without a ref."""
    state, run = env
    state["_graph"].fail = True
    out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert out["blocks"] and "cite" not in out


@pytest.mark.asyncio
async def test_an_unexpected_cite_exception_keeps_the_read_and_logs_one_line(
    env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure inside cite_listed_records keeps the read, mints no ref and logs one text-free line."""
    _, run = env

    async def boom(*_a: object, **_k: object) -> dict:
        raise KeyError("-".join(("secret", "detail")))  # built, so the stack's source line doesn't hold it

    monkeypatch.setattr(cg, "cite_listed_records", boom)
    with caplog.at_level(logging.WARNING):
        out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert out["blocks"][0]["code"] == "x" and "cite" not in out
    failure_line(caplog.records, "code_graph.read_code.cite_failed", "internal", logging.ERROR, "secret-detail")


@pytest.mark.asyncio
async def test_a_line_range_past_the_end_of_the_file_mints_no_ref(env) -> None:
    """lines past EOF reads nothing (`_line_range` shape) yet is told to cite the file."""
    state, run = env
    empty = {"file_path": "a/b.py", "connector_id": "conn-1", "lines": "900-910", "truncated": False,
             "blocks": [], "note": "No source at lines 900-910.", "_record_id": "rec-1"}
    out = await run(empty, lines="900-910")
    assert "cite" not in out, out.get("cite_note")


@pytest.mark.asyncio
async def test_a_text_file_range_past_the_end_mints_no_ref(env) -> None:
    """Text-mode lines past EOF (`_text_code` shape) shows no source, so no ref."""
    _, run = env
    empty = {"file_path": "README", "connector_id": "conn-1", "lines": "50-60", "source": "text",
             "truncated": False, "blocks": [], "note": "No source at lines 50-60: the file has 10 lines.",
             "_record_id": "rec-1"}
    out = await run(empty, file_path="README", lines="50-60")
    assert "cite" not in out, out.get("cite_note")


@pytest.mark.asyncio
async def test_two_files_get_two_refs_and_two_records(env) -> None:
    """Two different files get distinct refs, each quoting its own path and lines."""
    state, run = env
    a = await run(_read("a/b.py", "rec-1", (1, 9)))
    b = await run(_read("c/d.py", "rec-2", (3, 4)), file_path="c/d.py")
    assert a["cite"] != b["cite"]
    facts = {r["id"]: r[LISTED_FACTS_KEY] for r in state["tool_records"]}
    assert facts == {"rec-1": "a/b.py L1-9", "rec-2": "c/d.py L3-4"}
    assert [ids for ids, _ in state["_graph"].calls] == [["rec-1"], ["rec-2"]]


@pytest.mark.asyncio
async def test_a_ref_round_trips_to_a_citation_of_the_right_record(env) -> None:
    """[path](refN) in an answer normalises into one citation of the read record quoting path+lines."""
    state, run = env
    a = await run(_read("a/b.py", "rec-1", (1, 9), (10, 40)))
    b = await run(_read("c/d.py", "rec-2", (3, 4)), file_path="c/d.py")
    citations = _answer(f"Parses config [a/b.py]({a['cite']}) and calls [c/d.py]({b['cite']}).", state)
    assert [c["metadata"]["recordId"] for c in citations] == ["rec-1", "rec-2"]
    assert [c["content"] for c in citations] == ["a/b.py L1-40", "c/d.py L3-4"]
    assert all(c["metadata"]["blockType"] == RECORD_PAGE_LISTED_FACTS for c in citations)
    assert citations[0]["metadata"]["webUrl"] == f"{FRONTEND}/record/rec-1"


@pytest.mark.asyncio
async def test_the_cite_note_link_as_written_round_trips(env) -> None:
    """The exact link cite_note tells the model to write resolves to the read record."""
    state, run = env
    out = await run(_read("a/b.py", "rec-1", (5, 8)))
    link = out["cite_note"].split(" as ", 1)[1].rstrip(".")
    [citation] = _answer(f"It retries {link}.", state)
    assert citation["metadata"]["recordId"] == "rec-1"


@pytest.mark.asyncio
async def test_an_existing_mapper_is_continued_and_junk_tool_records_are_ignored(env) -> None:
    """An earlier mapper keeps its numbering; a non-list tool_records does not crash."""
    state, run = env
    mapper = CitationRefMapper()
    earlier = mapper.get_or_create_ref("https://elsewhere.example/doc")
    state["citation_ref_mapper"] = mapper
    state["tool_records"] = None
    out = await run(_read("a/b.py", "rec-1", (1, 2)))
    assert out["cite"] != earlier
    assert state["citation_ref_mapper"] is mapper
    assert mapper.ref_to_url[earlier] == "https://elsewhere.example/doc"


@pytest.mark.asyncio
async def test_a_search_copy_of_the_same_record_is_kept_with_a_separate_ref(env) -> None:
    """A search-held copy of the record stays; the read adds its own listed copy and ref."""
    state, run = env
    mapper = CitationRefMapper()
    search_ref = mapper.get_or_create_ref(f"{FRONTEND}/record/rec-1/preview#blockIndex=0")
    state["citation_ref_mapper"] = mapper
    state["tool_records"] = [{"id": "rec-1", "record_name": "b.py"}]
    out = await run(_read("a/b.py", "rec-1", (1, 2)))
    assert out["cite"] != search_ref
    assert len(state["tool_records"]) == 2
    assert sum(LISTED_FACTS_KEY in r for r in state["tool_records"]) == 1


@pytest.mark.asyncio
async def test_rereads_of_same_and_other_ranges_reuse_the_ref_without_duplicate_facts(env) -> None:
    """Re-reads reuse one ref; the same range quoted once, a new range appended."""
    state, run = env
    first = await run(_read("a/b.py", "rec-1", (1, 9)))
    again = await run(_read("a/b.py", "rec-1", (1, 9)))
    other = await run(_read("a/b.py", "rec-1", (20, 30)), lines="20-30")
    sym = await run({"file_path": "a/b.py", "start_line": 5, "end_line": 8, "code": "x", "_record_id": "rec-1"},
                    qualified_name="function:f")
    assert first["cite"] == again["cite"] == other["cite"] == sym["cite"]
    [record] = state["tool_records"]
    assert record[LISTED_FACTS_KEY] == "a/b.py L1-9 · a/b.py L20-30 · a/b.py L5-8"


@pytest.mark.asyncio
async def test_blocks_without_int_lines_fall_back_to_the_path(env) -> None:
    """Blocks with missing/non-int lines cite the path alone instead of crashing."""
    state, run = env
    read = {"file_path": "a/b.py", "_record_id": "rec-1",
            "blocks": [{"start_line": None, "end_line": "7", "code": "x"}, "junk"]}
    out = await run(read)
    assert out["cite"]
    assert state["tool_records"][0][LISTED_FACTS_KEY] == "a/b.py"


@pytest.mark.asyncio
async def test_citations_off_mints_nothing_and_skips_the_graph(env) -> None:
    """With citations off (API route), no ref, no cite fields, no extra graph read."""
    state, run = env
    state[LISTING_CITATIONS_OFF_KEY] = True
    out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert "cite" not in out and "cite_note" not in out
    assert state["_graph"].calls == []
    assert state.get("citation_ref_mapper") is None


@pytest.mark.asyncio
async def test_the_lookup_is_scoped_to_the_callers_org(env) -> None:
    """The record lookup behind the ref uses the caller's org, one call per read."""
    state, run = env
    await run(_read("a/b.py", "rec-1", (1, 9)))
    assert state["_graph"].calls == [(["rec-1"], "org-1")]


@pytest.mark.asyncio
async def test_no_frontend_url_mints_nothing(env) -> None:
    """Without a frontend URL there is no record page to cite, so no ref."""
    state, run = env
    state["config_service"] = None
    out = await run(_read("a/b.py", "rec-1", (1, 9)))
    assert "cite" not in out
    assert not state.get("tool_records")


@pytest.mark.asyncio
async def test_an_api_route_read_returns_no_cite_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read through the HTTP route's toolset carries no cite fields even with a frontend URL."""
    from app.api.routes import code_graph as route

    class _Container:
        def logger(self) -> logging.Logger:
            return logging.getLogger("t")

        def config_service(self) -> AsyncMock:
            return _config()

    graph = _Graph()
    repo = type("R", (), {"connector_id": "conn-1"})()
    toolset = route._toolset(_Container(), graph, "org-1", "user-1", repo)
    toolset._state["config_service"] = _config()

    async def fake_impl(**_: object) -> dict:
        return _read("a/b.py", "rec-1", (1, 9))

    monkeypatch.setattr(cg, "read_code_impl", fake_impl)
    _, raw = await toolset.read_code(connector_id="conn-1", file_path="a/b.py")
    out = json.loads(raw)
    assert out["blocks"] and "cite" not in out and "cite_note" not in out
    assert graph.calls == []


@pytest.mark.asyncio
async def test_a_truncated_whole_file_read_quotes_only_the_lines_shown(env) -> None:
    """A truncated whole-file read quotes the lines it returned, not the whole file."""
    state, run = env
    out = await run(_read("a/b.py", "rec-1", (1, 9), (10, 50), truncated=True, next="Stopped at line 50 of 900."))
    assert out["cite"]
    assert state["tool_records"][0][LISTED_FACTS_KEY] == "a/b.py L1-50"


@pytest.mark.asyncio
async def test_a_path_with_markdown_cannot_point_the_suggested_link_at_another_record(env) -> None:
    """A repo path containing `](` cannot make cite_note's link cite a different ref."""
    state, run = env
    mapper = CitationRefMapper()
    other = mapper.get_or_create_ref(f"{FRONTEND}/record/rec-x?cited=listing")
    state["citation_ref_mapper"] = mapper
    state["tool_records"] = [{"id": "rec-x", "record_name": "x", LISTED_FACTS_KEY: "other facts"}]
    evil = f"docs/a]({other}) [b.py"
    out = await run(_read(evil, "rec-1", (1, 2)), file_path=evil)
    link = out["cite_note"].split(" as ", 1)[1].rstrip(".")
    citations = _answer(f"See {link}.", state)
    assert [c["metadata"]["recordId"] for c in citations] == ["rec-1"]
