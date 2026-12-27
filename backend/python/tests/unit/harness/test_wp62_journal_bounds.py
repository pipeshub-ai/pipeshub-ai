"""WP-62 (WP62-JRNL-2..5, WP62-PART-2..3): no journal write that carries tool output can pass the store's limit.

A recorded child: ``journal.rejected operation=content.put reason=CONTENT_TOO_LARGE status=413`` right after
``engine.kernel.cut_short``. The refused put was the child's result document: ``EngineChildResult`` added the run's
whole citation state (every web block read, two 4.2 MB GitHub tree listings among them, the journal's
``x.pipeshub.citations.recorded`` payloads of 4,201,896 and 4,150,374 bytes), about 8.7 MB against Node's 8 MiB.
Each write that carries tool output is now bounded where it is made; this guard drives 20 MB of tool output through
every one of them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from app.agents.agent_loop.context import AgentContext
from app.harness.assembly import handoff_instructions as instructions
from app.harness.assembly.deep_route import ENGINE_FAILED_INSTRUCTION
from app.harness.citations import DELTA_MAX_BYTES, CitationJournal
from app.harness.engines.child_result import cited_sources
from harness_core.contracts import canonical_json
from harness_core.contracts.generated.common import ContentRef
from harness_core.effects.journal import JournalEffectLog
from harness_core.effects.results import decode_result
from harness_core.effects.types import ToolExecution
from harness_core.engines.outcome.briefing import ChildReport
from harness_core.journal.bounds import (
    ANSWER_MAX_BYTES,
    CHILD_RESULT_MAX_BYTES,
    CONTENT_MAX_BYTES,
    TOOL_RESULT_MAX_BYTES,
    bounded_child_document,
    bounded_text,
)
from harness_core.journal.children import STOPPED_EARLY_NOTES, child_result_document
from harness_core.journal.memory import InMemoryContentStore

if TYPE_CHECKING:
    from harness_core.kernel.durable.harness_channel import HarnessInstruction


def engine_failed_instruction(content: object) -> HarnessInstruction:
    """WP-89: the failed hand-off's instruction is the outcome briefing's, read once from the child's report."""
    return instructions.engine_failed_briefed(ChildReport.read(content))


HUGE = 20 * 1024 * 1024
# JSON text escapes into more bytes than it has characters: the worst case for a bound counted in characters.
QUOTED = '{"path": "a"}' * (HUGE // 13)


class _Sized(InMemoryContentStore):
    largest = 0

    async def put(self, data: bytes) -> ContentRef:
        _Sized.largest = max(_Sized.largest, len(data))
        assert len(data) <= CONTENT_MAX_BYTES, len(data)
        return await super().put(data)


async def test_wp62_jrnl_2_a_tool_result_of_20_mb_is_journaled_bounded_and_says_so() -> None:
    store = _Sized()
    log = JournalEffectLog(MagicMock(), store, MagicMock())
    for content in ("x" * HUGE, QUOTED, {"rows": ["y" * 1000] * 20_000}):
        event = await log.outcome_event("inv-1", ToolExecution(status="ok", content=content))
        ref = ContentRef.model_validate(event.data["resultRef"])
        kept, _ = decode_result(await store.get(ref))
        assert ref.size <= TOOL_RESULT_MAX_BYTES + 1024
        assert isinstance(kept, str) and "were not kept" in kept


async def test_wp62_jrnl_2_a_normal_result_is_untouched() -> None:
    store = InMemoryContentStore()
    log = JournalEffectLog(MagicMock(), store, MagicMock())
    event = await log.outcome_event("inv-1", ToolExecution(status="ok", content={"a": 1}))
    kept, _ = decode_result(await store.get(ContentRef.model_validate(event.data["resultRef"])))
    assert kept == {"a": 1}


def _context(web_records: list[dict[str, Any]], refs: dict[str, str]) -> AgentContext:
    context = AgentContext(
        org_id="org-1", user_id="u", user_email="u@example.com", user_info={"userId": "u", "orgId": "org-1"},
        org_info={"name": "T"}, logger=MagicMock(), llm=MagicMock(), retrieval_service=MagicMock(),
        graph_provider=MagicMock(), config_service=MagicMock(), blob_store=MagicMock(),
    )
    mapper = MagicMock()
    mapper.url_to_ref = refs
    context.tool_state["citation_ref_mapper"] = mapper
    context.tool_state["web_records"] = web_records
    return context


def _recorded_records() -> tuple[list[dict[str, Any]], dict[str, str]]:
    records = [
        {"url": f"https://api.github.com/tree#{i}", "content": QUOTED[:2000], "title": "tree"} for i in range(4400)
    ] + [{"url": "https://docs.pipeshub.com/#a", "content": "PipesHub indexes permissions.", "title": "docs"}]
    refs = {r["url"]: f"ref{n + 1}" for n, r in enumerate(records)}
    return records, refs


def test_wp62_jrnl_3_a_citation_delta_stays_under_its_bound() -> None:
    records, refs = _recorded_records()
    assert len(canonical_json(records)) > CONTENT_MAX_BYTES  # the recorded size, uncut
    delta = CitationJournal(_context(records, refs)).delta("call-1")
    assert delta is not None
    assert len(canonical_json(delta)) <= DELTA_MAX_BYTES


def test_wp62_jrnl_3_a_citation_delta_of_whole_records_and_refs_stays_under_its_bound() -> None:
    """A record's blob holds its document's blocks, and refs grow with every page read: neither is bounded upstream."""
    from app.harness.citations import TRIMMED_KEY

    context = _context([], {f"https://example.com/{i}": f"ref{i}" for i in range(1000)})
    context.tool_state["virtual_record_id_to_result"] = {
        f"vr{i}": {"id": f"r{i}", "record_name": f"doc {i}", "block_containers": {"blocks": [{"data": QUOTED[:200_000]}]}}
        for i in range(40)
    }
    delta = CitationJournal(context).delta("call-1")
    assert delta is not None
    assert len(canonical_json(delta)) <= DELTA_MAX_BYTES
    records = delta["records"]
    assert isinstance(records, dict) and len(records) == 40, "every record is still named"
    assert "block_containers" in records["vr0"], "the oldest records are kept whole"
    assert records["vr39"] == {"id": "r39", "record_name": "doc 39", TRIMMED_KEY: True}

    refs = CitationJournal(_context([], {f"https://example.com/{i}": f"ref{i}" for i in range(200_000)})).delta("c")
    assert refs is not None
    assert len(canonical_json(refs)) <= DELTA_MAX_BYTES
    assert isinstance(refs["refs"], list) and refs["refs"][0] == {"url": "https://example.com/0", "ref": "ref0"}


def test_wp62_jrnl_3_the_trims_size_is_counted_exactly() -> None:
    """What each step frees or costs (a stub, a dropped entry and its separators, an id in ``knownRecordIds``) is
    counted to the byte: the size it reports is the delta's."""
    from app.harness.citations import _bound  # pyright: ignore[reportPrivateUsage]

    meta = {f"k{j}": "m" * 900 for j in range(4)}
    cases: list[dict[str, Any]] = [
        {"records": {"old": {"id": "o", "d": "x" * (DELTA_MAX_BYTES - 40)}, "new": {"id": "n", "d": "y" * 10}}},
        {"records": {f"vr{i}": {"id": f"r{i}", **meta} for i in range(1500)}, "knownRecordIds": ["r0"]},
        {"finalResults": [{"metadata": {"recordId": f"b{i}", **meta}} for i in range(1500)], "refs": [], "webLinks": []},
    ]
    for data in cases:
        trimmed, before, after = _bound(data)
        assert trimmed > 0 and before > DELTA_MAX_BYTES
        assert after == len(canonical_json(data)) <= DELTA_MAX_BYTES


def test_wp62_jrnl_4_a_childs_sources_are_the_pages_its_answer_cites() -> None:
    records, refs = _recorded_records()
    sources = {"refs": [{"url": u, "ref": r} for u, r in refs.items()], "webRecords": records}
    cited = f"Onyx and PipesHub differ [docs]({refs['https://docs.pipeshub.com/#a']})."
    narrowed = cited_sources(sources, cited)
    assert narrowed["refs"] == [{"url": "https://docs.pipeshub.com/#a", "ref": "ref4401"}]
    assert [r["url"] for r in narrowed["webRecords"]] == ["https://docs.pipeshub.com/#a"]


def test_wp62_jrnl_5_a_child_document_too_large_keeps_its_answer_and_partial_flag() -> None:
    document = child_result_document(outcome="answered", output="partial findings " * 10, truncated_by="stall")
    document["x.pipeshub.citations"] = {"webRecords": [{"content": QUOTED[: 9 * 1024 * 1024]}]}
    document["files"] = [{"artifactId": "a1", "fileName": "report.md"}]
    bounded, cut = bounded_child_document(document)
    assert cut is True
    assert len(canonical_json(bounded)) <= CHILD_RESULT_MAX_BYTES
    assert bounded["output"] == document["output"]
    assert bounded["truncatedBy"] == "stall" and "stopped_early" in bounded
    assert bounded["files"] == document["files"]
    assert "x.pipeshub.citations" not in bounded

    long_answer = child_result_document(outcome="answered", output=QUOTED[: 5 * 1024 * 1024])
    bounded, cut = bounded_child_document(long_answer)
    assert cut and len(canonical_json(bounded)) <= CHILD_RESULT_MAX_BYTES
    assert "were not kept" in str(bounded["output"])


def test_wp62_jrnl_5_a_final_answer_is_bounded() -> None:
    assert len(canonical_json(bounded_text(QUOTED, ANSWER_MAX_BYTES))) <= ANSWER_MAX_BYTES
    assert bounded_text("short", ANSWER_MAX_BYTES) == "short"


def test_wp62_part_2_a_stalled_childs_note_says_why_it_stopped() -> None:
    assert "not making progress" in STOPPED_EARLY_NOTES["stall"]
    assert "spending limit" not in STOPPED_EARLY_NOTES["stall"]
    document = child_result_document(outcome="answered", output="x", truncated_by="stall")
    assert document["stopped_early"] == STOPPED_EARLY_NOTES["stall"]


def test_wp62_part_3_a_failed_child_with_saved_work_is_not_said_to_have_returned_nothing() -> None:
    """The recorded code_task result: failed, its fork at revision 25, not merged."""
    content = {
        "error": "commit_rejected",
        "output": "",
        "success": False,
        "workspace": {
            "fork": {"revision": 25, "workspaceId": "ws:s:fork:c"},
            "reason": "child_failed",
            "status": "not_merged",
        },
    }
    said = engine_failed_instruction(content).text
    assert "returned no answer" not in said
    assert "25 versions of its working files" in said and "'continue'" in said
    assert engine_failed_instruction({"error": "crash_loop", "success": False}).text == ENGINE_FAILED_INSTRUCTION


_MIB = 1024 * 1024


def _record(rid: str, size: int, connector: str = "DRIVE", **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "id": rid,
        "record_name": rid,
        "connector_name": connector,
        "block_containers": {"blocks": [{"data": "x" * size}]},
        **more,
    }


def _block(rid: str, size: int, connector: str = "DRIVE", **more: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"metadata": {"recordId": rid, "connector": connector, **more}, "content": "y" * size}


def _live(n: int, size: int) -> dict[str, Any]:
    return _block(
        f"live:JIRA:{n}", size, "JIRA", sourceKind="live", connectorId="c1", externalRecordId=f"J-{n}"
    )


def _trim_cases() -> dict[str, dict[str, Any]]:
    return {
        "records only": {"records": {f"vr{i}": _record(f"r{i}", _MIB) for i in range(8)}},
        "blocks only": {"finalResults": [_block(f"b{i}", _MIB) for i in range(8)]},
        "mixed": {
            "records": {f"vr{i}": _record(f"r{i}", _MIB) for i in range(4)},
            "finalResults": [_block(f"b{i}", _MIB) for i in range(4)],
            "toolRecords": [_block(f"t{i}", _MIB) for i in range(4)],
            "knownRecordIds": ["r0"],
        },
        "every entry": {"records": {"vr0": _record("r0", 5 * _MIB)}, "finalResults": [_block("b0", 5 * _MIB)]},
        "outside-written": {
            "records": {f"vr{i}": _record(f"r{i}", _MIB, "SLACK") for i in range(3)},
            "finalResults": [_block(f"b{i}", _MIB, "CONFLUENCE") for i in range(3)],
        },
        "live items": {"finalResults": [_live(i, _MIB) for i in range(6)]},
        "published": {"finalResults": [_block(f"p{i}", _MIB, publicationId=f"pub{i}") for i in range(6)]},
        "one huge outside-written entry": {"records": {"vr0": _record("r0", 12 * _MIB, "SLACK")}},
    }


def test_a_trimmed_delta_names_exactly_the_sources_and_integrity_of_the_whole_one() -> None:
    """While its stubs fit, a trimmed delta's label is the whole one's: no source lost, none made stricter."""
    import copy

    from app.harness.citations import bound_delta
    from app.harness.knowledge.provenance import untrusted_in
    from app.harness.labels import (
        citation_provenance,
        citation_sources,
        described_sources,
    )

    for name, whole in _trim_cases().items():
        trimmed = copy.deepcopy(whole)
        bound_delta(trimmed, log=MagicMock())
        assert trimmed != whole and len(canonical_json(trimmed)) <= DELTA_MAX_BYTES, name
        assert citation_sources(whole).complete, name
        assert citation_sources(trimmed) == citation_sources(whole), name
        assert citation_provenance(trimmed) == citation_provenance(whole), name
        assert untrusted_in(trimmed) == untrusted_in(whole), name
        assert [s for s, _ in described_sources(trimmed)] == [s for s, _ in described_sources(whole)], name


def test_when_stubs_do_not_fit_the_label_keeps_every_record_or_says_it_cannot() -> None:
    import copy

    from app.harness.citations import bound_delta
    from app.harness.knowledge.provenance import untrusted_in
    from app.harness.labels import citation_provenance, citation_sources

    meta = {f"k{j}": "m" * 900 for j in range(4)}
    whole: dict[str, Any] = {
        "finalResults": [
            *[_block(f"b{i}", 10, **meta) for i in range(1500)],
            *[_block(f"s{i}", 10, "SLACK", **meta) for i in range(3)],
            *[_live(i, 10) | {"metadata": {**_live(i, 10)["metadata"], **meta}} for i in range(3)],
        ]
    }
    trimmed = copy.deepcopy(whole)
    bound_delta(trimmed, log=MagicMock())
    assert len(canonical_json(trimmed)) <= DELTA_MAX_BYTES
    assert len(trimmed["finalResults"]) < len(whole["finalResults"]), "some stubs went"
    before_label, after_label = citation_sources(whole), citation_sources(trimmed)
    assert {s.record_id for s in after_label.sources} >= {s.record_id for s in before_label.sources if s.record_id}
    assert all(s.external_record_id in {f"J-{i}" for i in range(3)} for s in after_label.sources if s.kind == "live")
    assert citation_provenance(trimmed).readers == "principals"
    assert untrusted_in(trimmed) == untrusted_in(whole)
    known = trimmed["knownRecordIds"]
    assert len(known) == len(set(known))


def test_a_trimmed_delta_keeps_the_newest_entry_it_cannot_name() -> None:
    from app.harness.citations import bound_delta
    from app.harness.labels import citation_provenance, citation_sources

    data: dict[str, Any] = {
        "records": {
            **{f"vr{i}": _record(f"r{i}", _MIB) for i in range(7)},
            "vr7": {"record_name": "no id", "block_containers": {"blocks": [{"data": "x" * _MIB}]}},
        }
    }
    assert not citation_sources(data).complete
    bound_delta(data, log=MagicMock())
    assert "vr7" in data["records"]
    assert not citation_sources(data).complete
    assert citation_provenance(data).readers == "unknown"


def test_a_trimmed_delta_with_text_utf_8_cannot_hold_names_every_source_or_says_it_cannot() -> None:
    from app.harness.citations import _FIELD_MAX_ITEMS
    from app.harness.labels import citation_sources

    live = [*(_live(i % 10, 10) for i in range(_FIELD_MAX_ITEMS + 5)), _live(10, 10)]  # the last is the only one of its item
    before = citation_sources({"finalResults": live})
    live[0]["metadata"]["note"] = "half \ud800 pair"
    context = _context([], {})
    context.tool_state["final_results"] = live
    delta = CitationJournal(context).delta("c1")
    assert delta is not None
    canonical_json(delta)
    assert delta["finalResults"], "trimmed, not given up"
    after = citation_sources(delta)
    assert before.complete and (not after.complete or after.sources == before.sources)


def test_trimmed_web_records_keep_their_addresses_and_external_integrity() -> None:
    from app.harness.knowledge.provenance import WEB, untrusted_in
    from app.harness.labels import citation_provenance

    records, refs = _recorded_records()
    delta = CitationJournal(_context(records, refs)).delta("call-1")
    assert delta is not None
    assert len(canonical_json(delta)) <= DELTA_MAX_BYTES
    web = delta["webRecords"]
    assert isinstance(web, list) and len(web) == len(records)
    assert all(isinstance(r, dict) and r.get("url") for r in web)
    assert WEB in untrusted_in(delta)
    assert citation_provenance(delta).integrity == "external"


def test_a_delta_over_its_bound_is_logged_with_its_size_after_even_when_nothing_could_go() -> None:
    from app.harness.citations import bound_delta

    for data, fits in (
        ({"records": {f"vr{i}": _record(f"r{i}", _MIB) for i in range(8)}}, True),
        ({"knownRecordNames": [{"id": f"r{i}", "name": "n" * 1000} for i in range(5000)]}, True),
        ({"usage": [{"source": "s" * 1000} for _ in range(5000)]}, False),
    ):
        log = MagicMock()
        bound_delta(data, log=log, call_id="c")
        kwargs = log.warning.call_args.kwargs
        assert kwargs["bytesAfter"] == len(canonical_json(data))
        assert kwargs["fit"] is fits
        assert "dropped" not in kwargs and (kwargs["trimmed"] > 0) is fits, "stubbed entries are not lost ones"


def test_restore_leaves_trimmed_entries_out_of_the_tools_state() -> None:
    from app.harness.citations import EVENT, bound_delta

    data: dict[str, Any] = {
        "records": {f"vr{i}": _record(f"r{i}", _MIB) for i in range(8)},
        "webRecords": [{"url": f"https://example.com/{i}", "content": "w" * _MIB} for i in range(2)],
    }
    bound_delta(data, log=MagicMock())
    event = MagicMock(type=EVENT, data=data)
    context = _context([], {})
    context.tool_state.pop("citation_ref_mapper")
    import asyncio

    asyncio.run(CitationJournal(context).restore([event]))
    state = context.tool_state
    assert set(state["virtual_record_id_to_result"]) < set(data["records"])
    assert all("block_containers" in r for r in state["virtual_record_id_to_result"].values())
    assert all(r.get("content") for r in state.get("web_records") or [])


def _trimmed_child_sources() -> dict[str, Any]:
    """A child's cited sources over the bound: its newest record and block come back as stubs."""
    from app.harness.citations import bound_delta

    sources: dict[str, Any] = {
        "records": {f"vr{i}": _record(f"r{i}", _MIB) for i in range(6)},
        "finalResults": [
            _block(f"r{i}", _MIB) | {"virtual_record_id": f"vr{i}", "block_index": 0} for i in range(6)
        ],
    }
    bound_delta(sources, log=MagicMock())
    return sources


def test_a_parent_adopting_a_childs_trimmed_sources_keeps_its_own_whole_entries() -> None:
    from app.harness.assembly.deep import _merge  # pyright: ignore[reportPrivateUsage]
    from app.harness.citations import TRIMMED_KEY

    child = _trimmed_child_sources()
    assert any(r.get(TRIMMED_KEY) for r in child["records"].values())
    state: dict[str, Any] = {
        "virtual_record_id_to_result": {"vr5": _record("r5", 10)},
        "final_results": [_block("r5", 10) | {"virtual_record_id": "vr5", "block_index": 0}],
    }
    _merge(state, child)
    assert "block_containers" in state["virtual_record_id_to_result"]["vr5"], "the parent's whole record stays"
    assert all(not r.get(TRIMMED_KEY) for r in state["virtual_record_id_to_result"].values())
    assert all(not b.get(TRIMMED_KEY) for b in state["final_results"]), "a stub never takes a block's place"
    assert all(b.get("content") for b in state["final_results"])


def test_restore_and_adoption_keep_every_record_the_run_read_in_its_tool_state() -> None:
    import asyncio

    from app.harness.assembly.deep import _merge  # pyright: ignore[reportPrivateUsage]
    from app.harness.citations import EVENT
    from app.harness.classification import tool_state_records

    child = _trimmed_child_sources()
    every = {f"r{i}" for i in range(6)}

    state: dict[str, Any] = {}
    _merge(state, child)
    assert set(tool_state_records(state)()) == every

    context = _context([], {})
    context.tool_state.pop("citation_ref_mapper")
    asyncio.run(CitationJournal(context).restore([MagicMock(type=EVENT, data=child)]))
    assert set(tool_state_records(context.tool_state)()) >= every


def _child_cases() -> dict[str, dict[str, Any]]:
    return {
        "live": {"finalResults": [_live(i, _MIB) for i in range(6)]},
        "published": {"finalResults": [_block(f"p{i}", _MIB, publicationId=f"pub{i}") for i in range(6)]},
        "outside-written": {"records": {f"vr{i}": _record(f"r{i}", _MIB, "SLACK") for i in range(6)}},
    }


def test_an_adopted_childs_call_names_the_sources_and_integrity_of_its_cited_sources() -> None:
    from app.harness.assembly.deep import DeepCitations
    from app.harness.citations import TRIMMED_KEY, bound_delta
    from app.harness.knowledge.provenance import untrusted_in
    from app.harness.labels import citation_provenance, citation_sources

    for name, child in _child_cases().items():
        bound_delta(child, log=MagicMock())
        assert any(
            isinstance(e, dict) and e.get(TRIMMED_KEY)
            for f in ("records", "finalResults")
            for e in (child.get(f, {}).values() if isinstance(child.get(f), dict) else child.get(f, []))
        ), name
        context = _context([], {})
        context.tool_state.pop("citation_ref_mapper")
        _, events = DeepCitations(CitationJournal(context), context, MagicMock()).adopt(child, "answer", "call-1")
        (event,) = events
        assert citation_sources(event.data) == citation_sources(child), name
        assert citation_provenance(event.data) == citation_provenance(child), name
        assert untrusted_in(event.data) == untrusted_in(child), name
        assert not any(
            isinstance(r, dict) and r.get(TRIMMED_KEY)
            for r in (context.tool_state.get("final_results") or [])
        ), name


def test_a_stub_keeps_its_label_keys_whatever_their_length() -> None:
    import copy

    from app.harness.citations import bound_delta
    from app.harness.labels import citation_sources

    whole: dict[str, Any] = {
        "finalResults": [_block(f"p{i}", _MIB, publicationId="p" * 2000, connectorId="c" * 2000) for i in range(6)]
    }
    trimmed = copy.deepcopy(whole)
    bound_delta(trimmed, log=MagicMock())
    assert citation_sources(trimmed) == citation_sources(whole)
    assert all(b["metadata"]["publicationId"] == "p" * 2000 for b in trimmed["finalResults"])


def test_untrimmed_never_names_a_live_item_by_its_bare_id() -> None:
    from app.harness.citations import bound_delta, untrimmed

    child: dict[str, Any] = {"finalResults": [_live(i, _MIB) for i in range(6)]}
    bound_delta(child, log=MagicMock())
    assert not [k for k in untrimmed(child).get("knownRecordIds", []) if k.startswith("live:")]


def test_a_stub_goes_for_a_bare_id_only_when_the_id_names_the_same_source() -> None:
    """Past the stubs: a published, generated or attached record keeps its stub, since its bare id would read as a
    plain indexed record."""
    import copy

    from app.harness.citations import bound_delta
    from app.harness.labels import citation_sources

    meta = {f"k{j}": "m" * 900 for j in range(4)}
    whole: dict[str, Any] = {
        "finalResults": [
            *[_block(f"b{i}", 10, **meta) for i in range(400)],
            *[_block(f"p{i}", 10, publicationId=f"pub{i}", **meta) for i in range(250)],
            *[_block(f"g{i}", 10, "IMAGE_GENERATION", **meta) for i in range(250)],
            *[_block(f"a{i}", 10, "ATTACHMENTS", **meta) for i in range(250)],
        ]
    }
    trimmed = copy.deepcopy(whole)
    bound_delta(trimmed, log=MagicMock())
    assert len(trimmed["finalResults"]) < len(whole["finalResults"]), "some stubs went"
    assert citation_sources(trimmed) == citation_sources(whole)


def test_a_run_that_adopted_or_restored_stubs_still_names_them_in_what_it_hands_its_parent() -> None:
    import asyncio

    from app.harness.assembly.deep import CITATIONS_KEY, DeepCitations, SubAgentResult
    from app.harness.citations import EVENT, TRIMMED_KEY, bound_delta
    from app.harness.knowledge.provenance import untrusted_in
    from app.harness.labels import citation_sources

    for name, grandchild in _child_cases().items():
        bound_delta(grandchild, log=MagicMock())
        middle = _context([], {})
        middle.tool_state.pop("citation_ref_mapper")
        DeepCitations(CitationJournal(middle), middle, MagicMock()).adopt(grandchild, "answer", "call-1")
        shaped = asyncio.run(SubAgentResult(context=middle).shape({"output": "x"}, "answered"))
        exported = shaped[CITATIONS_KEY]
        assert isinstance(exported, dict), name
        assert citation_sources(exported) == citation_sources(grandchild), name
        assert untrusted_in(exported) == untrusted_in(grandchild), name
        assert not any(isinstance(b, dict) and b.get(TRIMMED_KEY) for b in middle.tool_state.get("final_results") or [])

        resumed = _context([], {})
        resumed.tool_state.pop("citation_ref_mapper")
        journal = CitationJournal(resumed)
        asyncio.run(journal.restore([MagicMock(type=EVENT, data=grandchild)]))
        assert journal.delta("next") is None, "what was restored is not journaled again"
        fresh = CitationJournal(resumed).delta()
        assert fresh is not None and citation_sources(fresh) == citation_sources(grandchild), name


def test_a_read_record_the_journal_trims_is_still_a_grounding_hit_after_restore() -> None:
    import asyncio

    from app.harness.citations import EVENT, TRIMMED_KEY, bound_delta
    from app.harness.grounding import hits_from_state

    # A read holds the stored record in both the records map and tool_records; two ~3 MiB copies pass the bound.
    read = _record("r1", 3 * _MIB) | {"virtual_record_id": "vr1", "record_name": "Quarterly Plan"}
    data: dict[str, Any] = {"records": {"vr1": dict(read)}, "toolRecords": [dict(read)]}
    before = [(h.name, h.record_id) for h in hits_from_state({"tool_records": [read]})]
    bound_delta(data, log=MagicMock())
    assert data["toolRecords"][0].get(TRIMMED_KEY)
    context = _context([], {})
    context.tool_state.pop("citation_ref_mapper")

    asyncio.run(CitationJournal(context).restore([MagicMock(type=EVENT, data=data)]))

    assert before == [("Quarterly Plan", "r1")]
    assert [(h.name, h.record_id) for h in hits_from_state(context.tool_state)] == before


def _restored(data: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from app.harness.citations import EVENT

    context = _context([], {})
    context.tool_state.pop("citation_ref_mapper")
    asyncio.run(CitationJournal(context).restore([MagicMock(type=EVENT, data=data)]))
    return context.tool_state


def test_a_subject_only_a_trimmed_blocks_text_names_is_found_as_it_was_before_the_restore() -> None:
    from app.harness.citations import TRIMMED_KEY, bound_delta
    from app.harness.grounding import assess, hits_from_state

    said = "The Orion Migrations start in May. "
    blocks = [_block(f"b{i}", _MIB, recordName=f"Notes {i}") for i in range(5)]
    blocks[4]["content"] = said + "filler " * (_MIB // 7)
    # Past what a live hit is matched on: found in neither state.
    blocks[3]["content"] = "filler " * (_MIB // 7) + "Zephyr rollout"
    live = hits_from_state({"final_results": blocks})
    data: dict[str, Any] = {"finalResults": blocks}
    bound_delta(data, log=MagicMock())
    assert all(b.get(TRIMMED_KEY) and "content" not in b for b in data["finalResults"][3:])
    restored = hits_from_state(_restored(data))

    for subject, status in (("Orion Migration", "found"), ("Zephyr rollout", "not_found"), ("Notes 4", "found")):
        assert assess(subject, live, searches=1).status == status
        # The hits come back whole ones first, so the names nearest a subject may come in another order.
        assert assess(subject, restored, searches=1).status == status


def test_the_words_of_trimmed_blocks_are_bounded_and_go_before_any_source_does() -> None:
    from app.harness.citations import (
        STUB_WORDS_MAX_BYTES,
        TRIMMED_KEY,
        _bound,  # pyright: ignore[reportPrivateUsage]
    )
    from app.harness.grounding import SEARCHABLE_WORDS_KEY

    def words(n: int) -> str:
        return " ".join(f"w{n}x{j}" for j in range(900))

    def held(data: dict[str, Any]) -> list[int]:
        return [len(canonical_json(b[SEARCHABLE_WORDS_KEY])) for b in data["finalResults"] if SEARCHABLE_WORDS_KEY in b]

    many: dict[str, Any] = {"finalResults": [_block(f"b{i}", 0) | {"content": words(i)} for i in range(1200)]}
    _, before, after = _bound(many)
    assert before > DELTA_MAX_BYTES >= after == len(canonical_json(many))
    assert 0 < sum(held(many)) <= STUB_WORDS_MAX_BYTES
    assert len(many["finalResults"]) == 1200, "every block is still named"

    meta = {f"k{j}": "m" * 900 for j in range(4)}
    crowded: dict[str, Any] = {"finalResults": [_block(f"b{i}", 0, **meta) | {"content": words(i)} for i in range(1100)]}
    _, _, after = _bound(crowded)
    assert after == len(canonical_json(crowded)) <= DELTA_MAX_BYTES
    assert len(crowded["finalResults"]) == 1100 and all(b.get(TRIMMED_KEY) for b in crowded["finalResults"])
    assert held(crowded) == []


def test_the_words_of_several_deltas_are_held_to_one_bound_when_exported_together() -> None:
    from app.harness.citations import STUB_WORDS_MAX_BYTES, STUBS_STATE_KEY
    from app.harness.grounding import SEARCHABLE_WORDS_KEY

    words = " ".join(f"w{j}" for j in range(1000))
    stubs = [
        {"metadata": {"recordId": f"b{i}", "connector": "DRIVE"}, "trimmed": True, SEARCHABLE_WORDS_KEY: f"n{i} {words}"}
        for i in range(2 * STUB_WORDS_MAX_BYTES // len(words))
    ]
    context = _context([], {})
    context.tool_state["final_results"] = [_block("live", 100)]
    context.tool_state[STUBS_STATE_KEY] = {"finalResults": stubs}

    exported = CitationJournal(context).cited(lambda whole: whole)

    assert exported is not None
    blocks: Any = exported["finalResults"]
    assert len(blocks) == len(stubs) + 1 and blocks[0]["content"], "every source, and the live excerpt"
    kept = [b[SEARCHABLE_WORDS_KEY] for b in blocks if SEARCHABLE_WORDS_KEY in b]
    assert 0 < sum(len(canonical_json(w)) for w in kept) <= STUB_WORDS_MAX_BYTES
    assert kept[-1] == stubs[-1][SEARCHABLE_WORDS_KEY], "the newest keep theirs"
    assert all(SEARCHABLE_WORDS_KEY in s for s in stubs), "the run's own state keeps them all"
