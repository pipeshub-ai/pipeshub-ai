"""Beside the matches a search shows (``HitChoice``): the names in a record's header, which are in the answer's label once
they are shown and follow the choice, and the two callers that hand the choice on."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.chat_modes.prefetch import PrefetchResult, prefetch_retrieval
from app.agents.chat_modes.setup import (
    ChatSetup,
    _apply_private_prefetch,
    apply_prefetch,
    start_prefetch,
)
from app.modules.agents.chat_extension import ChatExtension
from app.modules.agents.privacy.ledger import bind_ledger
from app.modules.retrieval.context.builder import KnowledgeContext
from app.modules.retrieval.context.evidence import evidence_tokens_of
from app.utils.chat_helpers import (
    LIVE_ISSUE_IDS_KEY,
    CitationRefMapper,
    headers_shown,
    record_to_message_content,
)
from app.utils.render_budget import RenderBudget
from tests.support.hit_choice import NOTE, LeavesOut, Notes
from tests.unit.modules.retrieval.context.test_context_renderer import (
    _record,
    _render,
    _unit,
)


@pytest.fixture
def choice(monkeypatch: pytest.MonkeyPatch) -> LeavesOut:
    made = LeavesOut("r2")

    class Chooses(ChatExtension):
        def hit_choice(self, state: Any) -> Any:  # noqa: ANN401
            return made

    monkeypatch.setattr(edition_services, "chat_extension", Chooses)
    return made


def _linked(vrid: str, *, text: str = "") -> dict[str, Any]:
    row = lambda rid: {"record_id": f"{rid}-{vrid}", "record_name": f"{rid} of {vrid}"}  # noqa: E731
    return {
        **_record(vrid, vrid.upper()), "node_relations": [{**row("child"), "labels": ["CHILD"]}, {**row("attached"), "labels": ["ATTACHMENT"]}],
        "address_links": {"mentioned_in": [row("memo")], "links_to": [row("ticket")]}, **({"text": text} if text else {}),
    }


def _names(vrid: str) -> set[str]:
    return {f"{kind}-{vrid}" for kind in ("child", "attached", "memo", "ticket", "parent")}


class TestTheNamesInAHeader:
    def test_the_records_a_shown_header_names_are_in_the_label(self) -> None:
        unit = {**_unit("a", 0, "alpha", 0.9), "parent_node_relation": {"record_id": "parent-a", "record_name": "Parent of a"}}
        with bind_ledger(notes := Notes()):
            rendered = _render([unit], {"a": _linked("a")})
        assert "memo of a" in rendered.text
        assert "Parent of a" in rendered.text
        assert notes.records == _names("a")

    def test_so_are_the_folders_it_is_in_but_not_its_app(self) -> None:
        line = "Location: Drive (App ID: app-1) -> Team (Record Group ID: group-1) -> Layoffs (Record ID: folder-1)"
        record = {**_record("a", "A"), "context_metadata": f"Record ID: id-a\n{line}\nSummary: Location: x (Record ID: no)"}
        with bind_ledger(notes := Notes()):
            assert "Layoffs" in _render([_unit("a", 0, "alpha", 0.9)], {"a": record}).text
        assert notes.nodes == {"group-1", "folder-1"}

    def test_so_are_those_its_own_fields_name(self) -> None:
        # A deal's products, one line each.
        text = "Record ID: id-a\nProducts in this deal:\n* [1] from records/product-1; product: Refund module"
        with bind_ledger(notes := Notes()):
            assert "Refund module" in _render([_unit("a", 0, "alpha", 0.9)], {"a": {**_record("a", "A"), "context_metadata": text}}).text
        assert notes.records == {"product-1"}

    def test_measuring_passages_names_nothing(self) -> None:
        with bind_ledger(notes := Notes()):
            assert evidence_tokens_of([_unit("a", 0, "alpha", 0.9)], {"a": _linked("a")}) > 0
        assert (notes.records, notes.nodes) == (set(), set())

    def test_a_record_cut_for_room_names_nothing(self) -> None:
        records = {"a": _linked("a"), "b": _linked("b")}
        units = [_unit("a", 0, "alpha", 0.9), _unit("b", 0, "beta", 0.1)]
        whole = len(_render(units, records).text)
        with bind_ledger(notes := Notes()):
            rendered = _render(units, records, max_chars=whole - 5)
        assert (rendered.omitted_records, "memo of b" in rendered.text) == (1, False)
        assert notes.records == _names("a") - {"parent-a"}

    def test_so_are_those_of_a_record_read_by_its_id(self) -> None:
        with bind_ledger(notes := Notes()):
            content, _ = record_to_message_content(_linked("a"), ref_mapper=CitationRefMapper())
        assert "memo of a" in "".join(part["text"] for part in content if part["type"] == "text")
        assert {"memo-a", "ticket-a"} <= notes.records

    def test_a_header_cut_to_size_names_only_what_is_left_of_it(self) -> None:
        line = "Location: Drive (App ID: app-1) -> Team (Record Group ID: group-1)"
        record = {**_linked("a"), "context_metadata": f"Record ID: id-a\n{line}\nSummary: {'long ' * 800}"}
        with bind_ledger(notes := Notes()):
            content, _ = record_to_message_content(record, ref_mapper=CitationRefMapper(), budget=RenderBudget(max_chars=2_500))
        assert "memo of a" not in "".join(part["text"] for part in content if part["type"] == "text")
        assert (notes.records, notes.nodes) == (set(), {"group-1"})

    def test_so_are_the_issues_a_ticket_s_live_lines_name_by_their_key(self) -> None:
        record = {**_record("a", "A"), "context_metadata": "Record ID: id-a\n* Parent: SEC-1 — Plans", LIVE_ISSUE_IDS_KEY: ["issue-1"]}
        with bind_ledger(notes := Notes()):
            record_to_message_content(record, ref_mapper=CitationRefMapper())
        assert notes.records == {"issue-1"}

    def test_so_are_those_beside_passages_rendered_before_they_were_shown(self) -> None:
        unit = {**_unit("a", 0, "alpha", 0.9), "parent_node_relation": {"record_id": "parent-a", "record_name": "Parent of a"}}
        with bind_ledger(notes := Notes()):
            headers_shown([unit, _unit("gone", 0, "x", 0.1)], {"a": _linked("a"), "b": _linked("b")})
        assert notes.records == _names("a")


async def test_what_a_record_read_by_its_id_names_follows_the_choice(choice: LeavesOut) -> None:
    tool = MagicMock(coroutine=AsyncMock(return_value={"ok": False, "not_available_ids": []}))
    context = SimpleNamespace(
        model_name="m", org_id="o1", user_id="u1", graph_provider=AsyncMock(), full_records_fetched=set(), tool_state={},
        is_multimodal_llm=False, context_length=128_000, query="", retrieval_service=None,
    )
    with (
        patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool) as build,
        patch("app.agents.actions.knowledge_graph.ops.fetch.ids_by_turn_filters", AsyncMock(return_value=None)),
        patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None),
    ):
        await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=["r1", "r2"],
        )
        # Both are read: they were asked for by their ids. What stands beside them is not.
        assert tool.coroutine.await_args.kwargs["record_ids"] == ["r1", "r2"]
        assert choice.asked == [(["r1", "r2"], 2)]
        for held in ("admit_ids", "admit_links"):
            assert await build.call_args.kwargs[held]({"r1", "r2"}) == {"r1"}
        # What belongs to a record may be named where a page that only links to it is not.
        with patch.object(LeavesOut, "named", AsyncMock(return_value=None)):
            await execute_fetch_record(context=context, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=["r1"])
            assert await build.call_args.kwargs["admit_ids"]({"r1", "r2"}) is None
            assert await build.call_args.kwargs["admit_links"]({"r1", "r2"}) == {"r1"}


async def test_a_record_read_by_its_id_names_no_folder_the_choice_does_not(choice: LeavesOut) -> None:
    where = "Record ID: {}\nLocation: Drive (App ID: app-1) -> {} (Record Group ID: {})"
    read = {**_record("a", "A"), "context_metadata": where.format("id-a", "Team", "g1")}
    kept, closed = where.format("r3", "Team", "g1"), where.format("r4", "Layoffs", "r2")
    waiting = {rid: {"status": "QUEUED", "name": rid, "context": text} for rid, text in (("r3", kept), ("r4", closed))}
    found = {
        "ok": True, "records": [read, {**_record("b", "B"), "context_metadata": where.format("id-b", "Layoffs", "r2")}],
        "not_available_ids": list(waiting), "unavailable_reasons": dict.fromkeys(waiting, "not_indexed_yet"),
        "not_indexed_records": waiting,
    }
    context = SimpleNamespace(
        model_name="m", org_id="o1", user_id="u1", graph_provider=AsyncMock(), full_records_fetched=set(), tool_state={},
        is_multimodal_llm=False, context_length=128_000, query="", retrieval_service=None,
    )
    with (
        bind_ledger(notes := Notes()),
        patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=MagicMock(coroutine=AsyncMock(return_value=found))),
        patch("app.agents.actions.knowledge_graph.ops.fetch.ids_by_turn_filters", AsyncMock(return_value=None)),
        patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None),
    ):
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=CitationRefMapper(), record_ids=["id-a", "id-b", "r3", "r4"],
        )
    assert "Record ID: id-b" in output.data
    assert "Record ID: r4" in output.data
    assert output.data.count("Team (Record Group ID: g1)") == 2
    assert "Layoffs" not in output.data
    assert notes.nodes == {"g1"}


class TestTheSearchBeforeTheFirstModelCall:
    async def test_it_shows_what_the_choice_shows_and_says_so(self, choice: LeavesOut) -> None:
        hits = [{"metadata": {"virtualRecordId": f"v{n}"}} for n in (1, 2)]
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200, "searchResults": hits, "virtual_to_record_map": {"v1": {"id": "r1"}, "v2": {"id": "r2"}},
        }
        built: list[Any] = []

        async def build(self: Any, results: Any, _records: Any, **_: Any) -> Any:  # noqa: ANN401
            built.append((self._choice, results))
            return KnowledgeContext([_unit("v1", 0, "alpha", 0.9)], {"v1": _record("v1", "One")})

        async def run(built_by: Any = build, **extra: Any) -> Any:  # noqa: ANN401
            with patch("app.agents.chat_modes.prefetch.KnowledgeContextBuilder.build", built_by):
                return await prefetch_retrieval(
                    query="q", org_id="o1", user_id="u1", retrieval_service=retrieval, graph_provider=object(), blob_store=object(),
                    filters={}, limit=10, is_multimodal_llm=False, previous_conversations=None, logger=logging.getLogger("t"), **extra,
                )
        assert (await run()).chosen_note == ""
        assert (await run(choice=choice)).chosen_note == NOTE
        assert built == [(None, hits), (choice, hits[:1])]

        nothing = AsyncMock(return_value=KnowledgeContext([], {}))
        empty = await run(nothing, choice=choice)
        assert (empty.is_empty, empty.chosen_note) == (True, NOTE)
        assert (await run(nothing)).chosen_note == ""

    async def test_a_turn_hands_it_the_edition_s_choice(self, choice: LeavesOut) -> None:
        setup = ChatSetup(chat_state={}, query_info={"query": "q"}, attachments=MagicMock(), ref_mapper=MagicMock(), blob_store=object())
        context = SimpleNamespace(tool_state={}, org_id="o1", user_id="u1", user_info={"userId": "u1"})
        started = AsyncMock(return_value=None)
        mod = "app.agents.chat_modes.setup"
        with patch(f"{mod}.prefetch_retrieval", started), patch(f"{mod}.spawn_in_request", side_effect=lambda coro: coro), \
                patch(f"{mod}.admission_from_state", return_value=None):
            await start_prefetch(  # type: ignore[misc]
                setup, context, SimpleNamespace(prefetch_retrieval=True), retrieval_service=object(), graph_provider=object(),
                is_multimodal_llm=False, log=logging.getLogger("t"),
            )
        assert started.await_args.kwargs["choice"] is choice

    @pytest.mark.parametrize("note", ["", NOTE])
    def test_the_model_reads_what_the_choice_says_after_the_context(self, note: str) -> None:
        context = SimpleNamespace(tool_state={}, attachment_image_blocks=[], needs_whole_document=False)
        goal = SimpleNamespace(constraints=[])
        result = PrefetchResult(
            formatted_context="Alpha.", final_results=[], virtual_record_id_to_result={}, tool_records=[],
            citation_ref_mapper=CitationRefMapper(), is_empty=False, chosen_note=note,
        )
        mod = "app.agents.chat_modes.setup"
        with patch(f"{mod}.turn_profile", return_value=SimpleNamespace(private=False)), \
                patch(f"{mod}.nameable_source_ids", return_value=None), patch(f"{mod}.ensure_fetch_full_record_available"):
            apply_prefetch(context, goal, result, registry=MagicMock(), log=logging.getLogger("t"))
        assert goal.constraints[-1].endswith("Alpha." + note)

    @pytest.mark.parametrize("note", ["", NOTE])
    def test_and_when_nothing_is_left_to_show(self, note: str) -> None:
        goal = SimpleNamespace(constraints=[])
        result = PrefetchResult(
            formatted_context="", final_results=[], virtual_record_id_to_result={}, tool_records=[],
            citation_ref_mapper=CitationRefMapper(), is_empty=True, chosen_note=note,
        )
        with patch("app.agents.chat_modes.setup.turn_profile", return_value=SimpleNamespace(private=False)):
            apply_prefetch(SimpleNamespace(tool_state={}), goal, result, registry=MagicMock(), log=logging.getLogger("t"))
        assert goal.constraints == ([NOTE.strip()] if note else [])

    async def test_the_label_gets_what_the_model_gets_and_not_what_was_found(self) -> None:
        found = KnowledgeContext([_unit("a", 0, "alpha", 0.9)], {"a": _linked("a")})
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {"status_code": 200, "searchResults": [{}], "virtual_to_record_map": {}}
        context = SimpleNamespace(tool_state={}, attachment_image_blocks=[], needs_whole_document=False)
        mod = "app.agents.chat_modes.setup"
        with bind_ledger(notes := Notes()):
            with patch("app.agents.chat_modes.prefetch.KnowledgeContextBuilder.build", AsyncMock(return_value=found)):
                result = await prefetch_retrieval(
                    query="q", org_id="o1", user_id="u1", retrieval_service=retrieval, graph_provider=object(), blob_store=object(),
                    filters={}, limit=10, is_multimodal_llm=False, previous_conversations=None, logger=logging.getLogger("t"),
                )
            assert "memo of a" in result.formatted_context
            assert notes.records == set()
            with patch(f"{mod}.turn_profile", return_value=SimpleNamespace(private=False)), \
                    patch(f"{mod}.nameable_source_ids", return_value=None), patch(f"{mod}.ensure_fetch_full_record_available"):
                apply_prefetch(context, SimpleNamespace(constraints=[]), result, registry=MagicMock(), log=logging.getLogger("t"))
        assert notes.records == {"id-a"} | _names("a") - {"parent-a"}

    @pytest.mark.parametrize("note", ["", NOTE])
    def test_so_does_the_model_of_a_private_mode(self, note: str) -> None:
        context = SimpleNamespace(tool_state={}, attachment_image_blocks=[], needs_whole_document=False)
        goal = SimpleNamespace(attachment_text="", constraints=[], request_text=lambda: "q")
        _apply_private_prefetch(context, goal, PrefetchResult(
            formatted_context="", final_results=[], virtual_record_id_to_result={}, tool_records=[],
            citation_ref_mapper=CitationRefMapper(), is_empty=True, chosen_note=note,
        ), log=logging.getLogger("t"))
        assert (NOTE.strip() in goal.attachment_text) is bool(note)
