"""A chat turn in Private CPU mode, through `POST /chat/stream`, with everything below the route real and the model
scripted: what the model is sent (prompt, tools, layout, size), what earlier turns it is given, which citations the
answer keeps, and that every model call carries its conversation.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from app.agents.agent_loop.compact_prompt import COMPACT_SYSTEM_PROMPT
from app.agents.chat_modes.prefetch import PrefetchResult
from app.agents.chat_modes.private_mode import FETCH_TOOL, SEARCH_TOOL
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.tokens import estimate_tokens
from app.api.routes.chatbot import askAIStream
from app.config.constants.service import config_node_constants
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.model_identity.call_context import (
    current_llm_purpose,
    peek_call_context,
)
from app.utils.chat_helpers import CitationRefMapper
from tests.integration.test_agent_turn_limit_e2e import (
    _request,
    _ScriptedChatModel,
    _tool_name,
)
from tests.integration.test_chat_stream_agent_loop_e2e import (
    _bound_as_auth,  # noqa: F401 - an autouse fixture, used by name
    _drain,
    _events_by_name,
    _mock_cancellation_registry,
    _mock_retrieval_service,
)
from tests.integration.test_chat_turn_layout_golden import _ConfigWithoutMode
from tests.support import chat_turn_fixtures as fx
from tests.support import scanned_po_turn as po
from tests.support.edition_defaults import edition_chat_driver  # noqa: F401 - a fixture, used by name
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - a fixture, used by name

pytestmark = pytest.mark.usefixtures("loop_caller_verified", "edition_chat_driver")

CPU = STARTING_BUDGETS["cpu"]
_TIME = {"currentTime": "2026-12-04T10:00:00+00:00", "timezone": "UTC"}
_CONVERSATION = "conv-5f2a"
# A two-turn conversation from the product docs, with the longest question of the same set as turn 3.
KIT_Q1 = "What does the indexing status 'Password protected' mean in PipesHub?"
KIT_Q2 = "Which action does the file's menu offer for a file in that state?"
KIT_Q3 = (
    "For the Kelpie K5 with serial number K5A-204417, what was the pH 7.00 deviation at calibration and when is "
    "the next calibration due?"
)
_DOC_REF = re.compile(r'<doc id="(ref\d+)"')


def _unscoped(system: str) -> str:
    """The system prompt after the line every request opens it with, keyed to the person it is for (#8185)."""
    line, found, rest = system.partition("\n")
    assert found and re.fullmatch(r"<cache-scope id=[0-9a-f]+/>", line), line
    return rest


class _CpuConfig(_ConfigWithoutMode):
    async def _get(self, key: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if key == "/services/aiModels":
            return {"aiMode": {"mode": "cpu"}}
        return await super()._get(key, *args, **kwargs)


class _Model(_ScriptedChatModel):
    """Records the tools it is bound with and the conversation each call carries; answers by citing what it was
    shown, plus whatever extra the test asks it to write."""

    tool_dicts: list[list[dict[str, Any]]] = []
    conversations: list[str | None] = []
    bindings: list[tuple[str | None, bool, str]] = []
    extra: str = ""

    def bind_tools(self, tools: list[Any], **kwargs: object) -> _Model:
        self.tool_dicts = [*self.tool_dicts, [{"name": _tool_name(t), "schema": t} for t in tools]]
        return super().bind_tools(tools, **kwargs)

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.calls.append(list(messages))
        context = peek_call_context()
        self.conversations = [*self.conversations, context.conversation_id if context else None]
        self.bindings = [*self.bindings, (
            context.conversation_id if context else None,
            bool(context and context.principal.is_user),
            current_llm_purpose(),
        )]
        refs = _DOC_REF.findall(_text(messages[-1]))
        cite = f" [source]({refs[0]})" if refs else ""
        return AIMessage(content=f"Every 14 days{cite}.{self.extra}")


def _graph() -> AsyncMock:
    """A graph where the asker reads none of the earlier turns' attachments."""
    graph = AsyncMock()
    graph.get_nodes_by_filters.return_value = []
    graph.get_nodes_by_field_in.return_value = []
    graph.check_access.return_value = AccessCheck()
    return graph


def _text(message: BaseMessage) -> str:
    content = message.content
    return content if isinstance(content, str) else json.dumps(content)


async def _turn(body: dict[str, Any], model: _Model, *, config: Any = None, prefetch: Any = fx.fake_prefetch,  # noqa: ANN401
                ) -> dict[str, list[dict]]:
    with (
        patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=(
            model, {"provider": "openAICompatible", "isMultimodal": False, "contextLength": 32768}, {},
        ))),
        patch("app.agents.chat_modes.setup.prefetch_retrieval", new=prefetch),
    ):
        response = await askAIStream(
            request=_request({"conversationId": _CONVERSATION, **body, **_TIME}),
            retrieval_service=_mock_retrieval_service(), graph_provider=_graph(),
            config_service=config or _CpuConfig(), cancellation_registry=_mock_cancellation_registry(),
        )
        events = _events_by_name(await _drain(response))
    assert "RUN_ERROR" not in events, events.get("RUN_ERROR")
    return events


def _humans(call: list[BaseMessage]) -> list[str]:
    return [_text(m) for m in call if isinstance(m, HumanMessage)]


def _prompt_tokens(call: list[BaseMessage], tools: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(_text(m)) for m in call) + estimate_tokens(json.dumps(tools))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    monkeypatch.delenv("SANDBOX_MODE", raising=False)


class TestFirstTurn:
    async def test_the_static_prompt_the_two_tools_and_one_merged_user_message(self) -> None:
        model = _Model()
        await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        call = model.calls[0]
        assert isinstance(call[0], SystemMessage) and _unscoped(call[0].content) == COMPACT_SYSTEM_PROMPT
        assert {t["name"] for t in model.tool_dicts[0]} <= {SEARCH_TOOL, FETCH_TOOL}
        [human] = _humans(call)
        assert human.startswith(f"{KIT_Q1}\n\n<doc id=\"ref")
        assert human.count("<doc id=") >= 1
        assert "Relevant internal knowledge" not in json.dumps([_text(m) for m in call])

    async def test_evidence_stays_within_its_budget(self) -> None:
        model = _Model()
        big = [("vr-backup", i, "Snapshot detail sentence for the retention policy. " * 12) for i in range(40)]
        with patch.object(fx, "PASSAGES", big):
            await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        [human] = _humans(model.calls[0])
        assert estimate_tokens(human.split("\n\n", 1)[1]) <= CPU.evidence_tokens

    async def test_agent_mode_is_served_as_a_quick_search(self) -> None:
        model = _Model()
        await _turn({"query": KIT_Q1, "chatMode": "agent"}, model)
        assert {t["name"] for t in model.tool_dicts[0]} <= {SEARCH_TOOL, FETCH_TOOL}
        assert "<doc id=" in _humans(model.calls[0])[-1]


class TestTurnThree:
    def _history(self, answer_tokens: int) -> list[dict[str, Any]]:
        answer = ("The status means the file is encrypted, so its text cannot be read. " * 40)[: answer_tokens * 4]
        return [
            {"role": "user_query", "content": KIT_Q1},
            {"role": "bot_response", "content": fx.answer_citing("vr-trash", 1, answer),
             "tool_results": [{"tool_name": SEARCH_TOOL, "tool_id": "t1", "status": "success",
                               "args": {"query": "password protected"}, "result": "SECRET-TOOL-OUTPUT " * 50}]},
            {"role": "user_query", "content": KIT_Q2,
             "attachments": [{"recordId": "rec-att", "recordName": "ATTACHED-NAME", "virtualRecordId": "vr-att"}]},
            {"role": "bot_response", "content": fx.answer_citing("vr-sla", 2, answer)},
        ]

    async def test_the_longest_turn_three_fits_four_thousand_tokens(self, record_property: Any) -> None:  # noqa: ANN401
        model = _Model()
        big = [(vrid, i, "Calibration record line with values and units. " * 10)
               for vrid in fx.RECORDS for i in range(10)]
        with patch.object(fx, "PASSAGES", big):
            await _turn({"query": KIT_Q3, "chatMode": "internal_search",
                         "previousConversations": self._history(CPU.max_output_tokens)}, model)
        call = model.calls[0]
        size = _prompt_tokens(call, model.tool_dicts[0])
        record_property("turn3_prompt_tokens", size)
        assert size <= CPU.max_prompt_tokens

    async def test_earlier_turns_give_only_their_question_and_answer(self) -> None:
        model = _Model()
        history = self._history(60)
        await _turn({"query": KIT_Q3, "chatMode": "internal_search", "previousConversations": history}, model)
        sent = json.dumps([_text(m) for m in model.calls[0]])
        assert "SECRET-TOOL-OUTPUT" not in sent and "ATTACHED-NAME" not in sent
        humans = _humans(model.calls[0])
        assert humans[:2] == [KIT_Q1, KIT_Q2]
        # Earlier answers come back without the citation links Node stored: none of them is citable in this turn.
        assert [_text(m) for m in model.calls[0] if m.type == "ai"] == [
            history[1]["content"].rsplit(" [1](", 1)[0], history[3]["content"].rsplit(" [1](", 1)[0],
        ]
        assert humans[-1].startswith(f"{KIT_Q3}\n\n<doc id=")

    async def test_a_follow_up_searches_with_this_question_then_the_previous_turn(self) -> None:
        asked: list[dict[str, Any]] = []

        async def recording(**kwargs: Any) -> Any:  # noqa: ANN401
            asked.append(kwargs)
            return await fx.fake_prefetch(**kwargs)

        await _turn({"query": KIT_Q2, "chatMode": "internal_search",
                     "previousConversations": self._history(60)[:2]}, _Model(), prefetch=recording)
        [call] = asked
        # This question first, then what the previous turn named: the status it asked about.
        assert call["query"] == f"{KIT_Q2}\nPassword protected" and call["force"] is True

    async def test_three_people_share_a_chat_and_c_gets_as_answer_only_what_nodes_filter_sent(self) -> None:
        # A asked about R (which C cannot read); Node sends C A's answer emptied, as its per-viewer filter does.
        rows = [
            {"role": "user_query", "content": "What are the 2027 salary bands?"},
            {"role": "bot_response", "content": ""},
            {"role": "user_query", "content": "And when is the review?"},
            {"role": "bot_response", "content": "In March."},
        ]
        model = _Model()
        await _turn({"query": "Who runs it?", "chatMode": "internal_search", "previousConversations": rows}, model)
        sent = json.dumps([_text(m) for m in model.calls[0]])
        assert "salary bands are" not in sent and "In March." in sent


class TestCitations:
    async def test_only_this_turns_evidence_is_cited_and_everything_else_is_plain_text(self) -> None:
        model = _Model(extra=(
            " See [the SLA](rec-sla-0002), [x](ref99), [y](https://evil.example.com/?d=1) and"
            " https://evil.example.com/raw."
        ))
        events = await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        result = events["RUN_FINISHED"][0]["result"]
        answer = result["answer"]
        for leaked in ("rec-sla-0002", "ref99", "evil.example.com"):
            assert leaked not in answer
        assert "the SLA" in answer
        assert len(result["citations"]) == 1
        assert fx.FRONTEND in answer


    async def test_only_passages_the_model_was_shown_are_citable(self) -> None:
        # More readable passages than the evidence budget shows; the model cites ids past the shown ones too.
        many = [(vrid, i, "Retention detail sentence with units and dates. " * 8) for vrid in fx.RECORDS for i in range(20)]
        model = _Model(extra=" " + " ".join(f"[source](ref{i})" for i in range(1, len(many) + 1)))
        with patch.object(fx, "PASSAGES", many):
            events = await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        shown = set(_DOC_REF.findall(_humans(model.calls[0])[-1]))
        assert 0 < len(shown) < len(many)
        result = events["RUN_FINISHED"][0]["result"]
        assert 0 < len(result["citations"]) <= len(shown)

    async def test_a_link_from_injected_text_keeps_no_target_in_any_form(self) -> None:
        model = _Model(extra=(
            " (https://evil.example/?d=S1) [click](https://evil.example/?d=S2 \"t\") [a [b] c](https://evil.example/?d=S3)"
            " [x](<https://evil.example/a b?d=S4>) HTTPS://evil.example/?d=S5 www.evil.example/?d=S6"
        ))
        events = await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        result = events["RUN_FINISHED"][0]["result"]
        assert "evil" not in result["answer"].lower()
        assert all("evil" not in str(c) for c in result["citations"])
        live = [e["delta"] for e in events.get("TEXT_MESSAGE_CONTENT", [])]
        assert live and all("evil" not in d.lower() for d in live)


class _PurchaseOrderModel(_Model):
    """Answers as the model did on the scanned purchase order: every fact cites the passage it came from."""

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.calls.append(list(messages))
        ids = {title: ref for ref, title in re.findall(r'<doc id="(ref\d+)" title="([^"]*)"', _text(messages[-1]))}
        return AIMessage(content=po.ANSWER.format(
            po=ids["scan-Purchase-Order-PO-55810"], inventory=ids["inventory-snapshot-2026-10-31"],
        ))


async def _purchase_order_prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401 - prefetch_retrieval's keywords
    rendered, records = await po.rendered_units()
    return PrefetchResult(
        formatted_context="shown", final_results=rendered.units, virtual_record_id_to_result=records,
        tool_records=list(records.values()), citation_ref_mapper=kwargs.get("ref_mapper"), is_empty=False,
        ranked_results=rendered.ranked,
    )


class TestBlockCitations:
    async def test_each_fact_of_a_passage_of_several_blocks_cites_its_own_block(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A summary request: at the cpu whole-read size its evidence would shrink to make room for the purchase
        # order's whole read and drop the inventory passage this answer cites. Sized like an ordinary fetch, the
        # evidence stays whole and the turn still shows the passages of several blocks this test is about.
        monkeypatch.setenv("PIPESHUB_PRIVATE_AI_BUDGET", json.dumps({"cpu": {"full_fetch_tokens": CPU.fetch_tokens}}))
        events = await _turn({"query": po.QUESTION, "chatMode": "internal_search"}, _PurchaseOrderModel(),
                             prefetch=_purchase_order_prefetch)
        result = events["RUN_FINISHED"][0]["result"]
        links = re.findall(r"\[(\d+)\]\(https://[^)]+/record/([^/]+)/preview#blockIndex=(\d+)\)", result["answer"])
        assert [(record, int(index)) for _, record, index in links] == po.ANSWER_BLOCKS
        stored = {c["chunkIndex"]: c for c in result["citations"]}
        for number, record, _ in links:
            assert stored[int(number)]["metadata"]["recordId"] == record
        oc12b = next(n for n, record, _ in links if record == po.INVENTORY)
        assert stored[int(oc12b)]["content"].startswith("sku: OC-12B,")
        live = "".join(e["delta"] for e in events.get("TEXT_MESSAGE_CONTENT", []))
        assert "blockIndex=13" in live


# A record the prefetch showed two passages of; a list question needs all of it. Longer than one cpu whole read,
# within twice it, so the read is in reading order (`fetch.WHOLE_IN_ORDER_FACTOR`).
_PLAN = {"id": "rec-plan-0009", "record_name": "Management Action Plan", "origin": "UPLOAD"}
_PLAN_ITEMS = [f"Action {i}: item {i} of the plan, owned by owner {i}. " + "Detail of the action. " * 4 for i in range(70)]


def _plan_url(index: int) -> str:
    return fx.build_block_web_url(fx.FRONTEND, _PLAN["id"], index)


async def _plan_prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401 - prefetch_retrieval's keywords
    from app.utils.chat_helpers import CitationRefMapper

    mapper = kwargs.get("ref_mapper") or CitationRefMapper()
    units = [
        {"virtual_record_id": "vr-plan", "block_index": i, "block_type": "text", "content": _PLAN_ITEMS[i],
         "block_web_url": _plan_url(i), "metadata": {"recordId": _PLAN["id"], "recordName": _PLAN["record_name"]}}
        for i in (7, 19)
    ]
    record = {
        **_PLAN, "virtual_record_id": "vr-plan", "frontend_url": fx.FRONTEND,
        "block_containers": {
            "blocks": [{"index": i, "type": "text", "data": text} for i, text in enumerate(_PLAN_ITEMS)],
            "block_groups": [],
        },
    }
    return PrefetchResult(
        formatted_context="shown", final_results=units, virtual_record_id_to_result={"vr-plan": record},
        tool_records=[record], citation_ref_mapper=mapper, is_empty=False, ranked_results=units,
    )


class _OwnGate:
    """The read gate as the asker's own records answer it."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
        from harness_core.knowledge.publications import ReadGrant

        return {rid: ReadGrant("own") for rid in ids}


class _FetchByRefModel(_Model):
    """Reads the whole document it was shown, by its ref, then lists what it read without saying it is partial."""

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.calls.append(list(messages))
        if len(self.calls) == 1:
            ref = _DOC_REF.findall(_text(messages[-1]))[0]
            return AIMessage(content="", tool_calls=[
                {"name": FETCH_TOOL, "args": {"record_ids": [ref], "mode": "full"}, "id": "call-fetch"},
            ])
        shown = [m for m in messages if isinstance(m, HumanMessage)][-1]
        return AIMessage(content=f"The plan's actions: Action 0, Action 1 [source]({_DOC_REF.findall(_text(shown))[0]}).")


class TestFetchByRef:
    async def test_the_model_reads_a_shown_document_whole_by_its_ref_and_the_answer_says_it_is_partial(self) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE
        from harness_core.knowledge.publications import ReadGrant

        asked: list[list[str]] = []

        class _Gate:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def decide_grants(self, ids: list[str]) -> dict[str, ReadGrant]:
                asked.append(list(ids))
                return {rid: ReadGrant("own") for rid in ids}

        model = _FetchByRefModel()
        with patch("app.utils.fetch_full_record.RecordReadGate", _Gate):
            # Not judged a whole-document request, so the server reads nothing itself: the model asks for it.
            events = await _turn({"query": "Read the management action plan and tell me who owns action 7.",
                                  "chatMode": "internal_search"}, model, prefetch=_plan_prefetch)
        assert FETCH_TOOL in {t["name"] for t in model.tool_dicts[0]}, "fetch is offered on the first call"
        assert _PLAN["id"] not in _humans(model.calls[0])[-1], "the evidence names documents by ref only"
        assert asked == [[_PLAN["id"]]], "the ref reached the read gate as its record's id"
        fetched = _text(model.calls[1][-1])
        positions = [fetched.index(f"Action {i}:") for i in range(5)]
        assert positions == sorted(positions), "the record is read from its start, in order"
        assert re.search(rf"\[record continues; \d+ of {len(_PLAN_ITEMS)} sections shown\]", fetched)
        answer = events["RUN_FINISHED"][0]["result"]["answer"]
        assert answer.rstrip().splitlines()[-1].startswith(PARTIAL_ANSWER_NOTE)


    async def test_a_list_request_whose_record_cannot_be_read_is_told_to_fetch_and_its_answer_says_it_is_partial(
        self,
    ) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT

        model = _Model()
        events = await _turn({"query": "List all actions in the management action plan, each with its owner.",
                              "chatMode": "internal_search"}, model, prefetch=_plan_prefetch)
        assert _humans(model.calls[0])[-1].endswith(WHOLE_DOCUMENT_HINT)
        assert len(model.calls) == 1, "the model answered without a fetch"
        assert events["RUN_FINISHED"][0]["result"]["answer"].rstrip().splitlines()[-1].startswith(PARTIAL_ANSWER_NOTE)

    async def test_an_ordinary_question_gets_no_hint_and_no_note(self) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT

        model = _Model()
        events = await _turn({"query": "Who owns action 7?", "chatMode": "internal_search"}, model,
                             prefetch=_plan_prefetch)
        assert WHOLE_DOCUMENT_HINT not in _humans(model.calls[0])[-1]
        assert PARTIAL_ANSWER_NOTE not in events["RUN_FINISHED"][0]["result"]["answer"]

    async def test_a_list_request_shown_the_whole_document_gets_no_hint_and_no_note(self) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT

        async def whole(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401
            result = await _plan_prefetch(**kwargs)
            blocks = result.virtual_record_id_to_result["vr-plan"]["block_containers"]["blocks"]
            blocks[:] = [b for b in blocks if b["index"] in (7, 19)]  # the record holds exactly the two blocks shown
            return result

        model = _Model()
        events = await _turn({"query": "List all actions in the management action plan, each with its owner.",
                              "chatMode": "internal_search"}, model, prefetch=whole)
        assert WHOLE_DOCUMENT_HINT not in _humans(model.calls[0])[-1]
        assert PARTIAL_ANSWER_NOTE not in events["RUN_FINISHED"][0]["result"]["answer"]


# Long-set questions that got no evidence in cpu mode: a recap word beside a title's year read as a period, and the
# timeline tool the search was skipped for is not one of the mode's tools.
_NO_EVIDENCE_QUERIES = [
    "In VBI's annual report FY2026, how did headcount change during 2026, and what was voluntary attrition for the year?",
    "Summarize the VBI Group Policy Manual 2027.",
    "Summarize the internal audit report IA-2026-07 on Project Tidewatch.",
    "Summarize the long-term supply agreement SA-2027-004 between VBI and Ostrava Photonics.",
    "Summarize the board pack for VBI's board meeting of 10 December 2026.",
]


class _AuditPlanPrefetch:
    """Evidence from two records: the action plan and the audit report it answers, two passages each."""

    @staticmethod
    async def prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401
        result = await _plan_prefetch(**kwargs)
        mapper = result.citation_ref_mapper
        audit = {"id": "rec-audit-0010", "record_name": "Internal Audit Report", "origin": "UPLOAD",
                 "virtual_record_id": "vr-audit", "frontend_url": fx.FRONTEND,
                 "block_containers": {"blocks": [{"index": i, "type": "text", "data": f"Finding {i}. " * 20}
                                                 for i in range(40)], "block_groups": []}}
        units = [
            {"virtual_record_id": "vr-audit", "block_index": i, "block_type": "text", "content": f"Finding {i}. " * 20,
             "block_web_url": fx.build_block_web_url(fx.FRONTEND, audit["id"], i),
             "metadata": {"recordId": audit["id"], "recordName": audit["record_name"]}}
            for i in (3, 9)
        ]
        mixed = [result.final_results[0], units[0], result.final_results[1], units[1]]
        for unit in units:
            mapper.get_or_create_ref(unit["block_web_url"])
        return PrefetchResult(
            formatted_context="shown", final_results=mixed,
            virtual_record_id_to_result={**result.virtual_record_id_to_result, "vr-audit": audit},
            tool_records=[*result.tool_records, audit], citation_ref_mapper=mapper, is_empty=False, ranked_results=mixed,
        )


class _RecordingGate(_OwnGate):
    asked: list[list[str]] = []

    async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
        _RecordingGate.asked.append(list(ids))
        return await super().decide_grants(ids)


class TestTheServerReadsTheOneDocumentAsked:
    """A whole-document request whose evidence points at one record gets that record read by the server into the
    first model call (no tool call, so no second call); the marker and the partial note stay. More than one
    document, or a comparison, keeps the fetch tool."""

    LIST = "List all actions in the management action plan, each with its owner."

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    async def test_one_clear_target_is_read_into_the_first_call(self) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, WHOLE_READ_NOTE

        model = _Model()
        events = await _turn({"query": self.LIST, "chatMode": "internal_search"}, model, prefetch=_plan_prefetch)
        assert len(model.calls) == 1, "answered in one model call"
        human = _humans(model.calls[0])[-1]
        evidence, read = human.split(WHOLE_READ_NOTE)
        assert _PLAN["id"] not in evidence, "the evidence names documents by ref only"
        positions = [read.index(f"Action {i}:") for i in range(5)]
        assert positions == sorted(positions), "read from its start, in order"
        assert re.search(rf"\[record continues; \d+ of {len(_PLAN_ITEMS)} sections shown\]", read)
        assert WHOLE_DOCUMENT_HINT not in human
        assert _RecordingGate.asked == [[_PLAN["id"]]], "the asker's access was checked for the read"
        assert events["RUN_FINISHED"][0]["result"]["answer"].rstrip().splitlines()[-1].startswith(PARTIAL_ANSWER_NOTE)

    async def test_a_fetch_of_the_record_the_server_read_is_answered_with_one_line(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE

        model = _FetchByRefModel()
        await _turn({"query": self.LIST, "chatMode": "internal_search"}, model, prefetch=_plan_prefetch)
        assert REPEAT_WHOLE_READ_NOTE in _text(model.calls[1][-1])
        assert _RecordingGate.asked == [[_PLAN["id"]]], "the record was read once"

    @pytest.mark.parametrize("query", [
        "Compare the management action plan and the internal audit report.",
        "List all actions in the management action plan and all findings in the audit report.",
    ])
    async def test_two_documents_keep_the_fetch_tool(self, query: str) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": query, "chatMode": "internal_search"}, model, prefetch=_AuditPlanPrefetch.prefetch)
        human = _humans(model.calls[0])[-1]
        assert WHOLE_READ_NOTE not in human and _RecordingGate.asked == []
        assert human.endswith(WHOLE_DOCUMENT_HINT)

    async def test_a_comparison_within_one_documents_evidence_keeps_the_fetch_tool(self) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": "Compare all actions in the management action plan with each other.",
                     "chatMode": "internal_search"}, model, prefetch=_plan_prefetch)
        assert WHOLE_READ_NOTE not in _humans(model.calls[0])[-1] and _RecordingGate.asked == []


class TestAWholeRecordReadFitsThePrompt:
    """The server's whole read may use up to `full_fetch_tokens`, within what the context's low-water mark leaves
    after the history, the request and the evidence: the first call fits the cpu prompt cap, keeps the history, and
    the record arrives whole up to its "continues" line (no later layer cuts its tail)."""

    @pytest.mark.parametrize("with_history", [False, True], ids=["first-turn", "history-at-cap"])
    @pytest.mark.parametrize("full", [1_200, 1_800, 2_400])
    async def test_the_first_call_fits_max_prompt_tokens(
        self, full: int, with_history: bool, monkeypatch: pytest.MonkeyPatch, record_property: Any,  # noqa: ANN401
    ) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        monkeypatch.setenv("PIPESHUB_PRIVATE_AI_BUDGET", json.dumps({"cpu": {"full_fetch_tokens": full}}))
        monkeypatch.setattr(sys.modules[__name__], "_PLAN_ITEMS", [
            f"Action {i}: item {i} of the plan, owned by owner {i}. " + "Detail of the action and its evidence. " * 6
            for i in range(120)
        ])
        history = TestARealSizedCpuTurn()._history() if with_history else []
        model = _Model()
        with patch("app.utils.fetch_full_record.RecordReadGate", _OwnGate):
            await _turn({"query": "List all actions in the management action plan, each with its owner.",
                         "chatMode": "internal_search", "previousConversations": history}, model, prefetch=_plan_prefetch)
        [call] = model.calls
        size = _prompt_tokens(call, model.tool_dicts[0])
        read = _humans(call)[-1].split(WHOLE_READ_NOTE)[1]
        record_property("prompt_tokens", size)
        record_property("read_tokens", estimate_tokens(read))
        assert size <= CPU.max_prompt_tokens
        assert CPU.fetch_tokens < estimate_tokens(read) <= full, "the whole read used more than an ordinary fetch"
        assert "[record continues;" in read and "Do NOT use external URLs as citations." in read, "its tail was kept"
        assert [_text(m) for m in call if m.type == "ai"] == [h["content"] for h in history[1::2]]


class TestEveryCpuTurnGetsEvidence:
    @pytest.fixture(autouse=True)
    def _timeline_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TIMELINE_SUMMARIES", raising=False)

    @pytest.mark.parametrize("query", _NO_EVIDENCE_QUERIES)
    async def test_the_question_is_searched_and_answered_from_passages(self, query: str) -> None:
        model = _Model()
        await _turn({"query": query, "chatMode": "internal_search"}, model)
        assert "<doc id=" in _humans(model.calls[0])[-1]

    async def test_cloud_still_hands_a_period_recap_to_the_timeline(self) -> None:
        searched: list[str] = []

        async def recording(**kwargs: Any) -> Any:  # noqa: ANN401
            searched.append(kwargs.get("query") or "")
            return await fx.fake_prefetch(**kwargs)

        await _turn({"query": "Summarize what happened in December 2026", "chatMode": "internal_search"}, _Model(),
                    config=_ConfigWithoutMode(), prefetch=recording)
        assert searched == []


class TestConversationBinding:
    @pytest.mark.parametrize("config", [_CpuConfig, _ConfigWithoutMode], ids=["cpu", "cloud"])
    async def test_every_model_call_carries_the_conversation(self, config: type) -> None:
        model = _Model()
        await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model, config=config())
        assert model.conversations and set(model.conversations) == {_CONVERSATION}


class TestSixTurnPrefix:
    async def test_each_turn_extends_the_previous_prompt_until_a_planned_cut(self) -> None:
        """Turn n+1 sends turn n's prompt byte for byte up to turn n's user message, then that question alone, its
        answer and the new turn: a layout a local server's prompt cache keeps."""
        questions = [f"Question {i}: how are snapshots handled in case {i}?" for i in range(6)]
        rows: list[dict[str, Any]] = []
        sent: list[list[tuple[str, str]]] = []
        for question in questions:
            model = _Model()
            await _turn({"query": question, "chatMode": "internal_search", "previousConversations": list(rows)}, model)
            sent.append([(m.type, _text(m)) for m in model.calls[0]])
            rows += [{"role": "user_query", "content": question},
                     {"role": "bot_response", "content": f"Answer to {question}"}]
        for before, after, question in zip(sent, sent[1:], questions, strict=False):
            assert after[: len(before) - 1] == before[:-1]
            assert after[len(before) - 1 : len(before) + 1] == [("human", question), ("ai", f"Answer to {question}")]
            assert after[-1][1].startswith(f"Question {questions.index(question) + 1}:")


class _CpuConfigWithInstructions(_CpuConfig):
    async def _get(self, key: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if key == config_node_constants.SYSTEM_PROMPTS.value:
            return {"customSystemPrompt": "Answer in British English."}
        return await super()._get(key, *args, **kwargs)


class TestWorkspaceInstructions:
    async def test_they_sit_between_the_static_prefix_and_the_first_user_message(self) -> None:
        model = _Model()
        await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model, config=_CpuConfigWithInstructions())
        system, first = model.calls[0][0], model.calls[0][1]
        assert _unscoped(system.content) == f"{COMPACT_SYSTEM_PROMPT}\n\n## Workspace instructions\nAnswer in British English."
        assert isinstance(first, HumanMessage) and _text(first).startswith(KIT_Q1)


async def _agent_turn(agent_id: str, body: dict[str, Any], model: _Model) -> Any:  # noqa: ANN401
    from app.api.routes.agent import chat_stream

    request = _request({"conversationId": _CONVERSATION, **body, **_TIME})
    request.body = AsyncMock(return_value=json.dumps({"conversationId": _CONVERSATION, **body, **_TIME}).encode())
    services = {
        "logger": logging.getLogger("private-agent-route"), "config_service": _CpuConfig(),
        "graph_provider": _graph(), "retrieval_service": _mock_retrieval_service(),
    }
    with (
        patch("app.api.routes.agent.get_services", new=AsyncMock(return_value=services)),
        patch("app.api.routes.agent.resolved_turn_or_401", new=AsyncMock(return_value=None)),
        patch("app.api.routes.agent.load_entity_vector_store", new=AsyncMock(return_value=None)),
        patch("app.api.routes.agent.get_run_cancellation_registry",
              new=AsyncMock(return_value=_mock_cancellation_registry())),
        patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=(
            model, {"provider": "openAICompatible", "isMultimodal": False, "contextLength": 32768}, {},
        ))),
        patch("app.agents.chat_modes.setup.prefetch_retrieval", new=fx.fake_prefetch),
    ):
        response = await chat_stream(request, agent_id)
        return _events_by_name(await _drain(response))


class TestAgentRoute:
    async def test_the_assistants_agent_mode_is_served_as_a_quick_search(self) -> None:
        """The web chat's agent mode and the OpenAI-compatible API both reach the assistant on this route."""
        model = _Model()
        events = await _agent_turn("agentIdPlaceholder", {"query": KIT_Q1, "chatMode": "agent"}, model)
        assert "RUN_ERROR" not in events, events.get("RUN_ERROR")
        assert _unscoped(model.calls[0][0].content) == COMPACT_SYSTEM_PROMPT
        assert {t["name"] for t in model.tool_dicts[0]} <= {SEARCH_TOOL, FETCH_TOOL}
        assert "<doc id=" in _humans(model.calls[0])[-1]

    async def test_a_built_agent_is_refused_with_its_code(self) -> None:
        from fastapi import HTTPException

        model = _Model()
        with pytest.raises(HTTPException) as refused:
            await _agent_turn("agent-key-1", {"query": KIT_Q1, "chatMode": "quick"}, model)
        assert refused.value.status_code == 400 and refused.value.detail["code"] == "AI_MODE_AGENTS_OFF"
        assert model.calls == []


class TestMainCallBinding:
    """The main answer call carries the conversation, a person and the main usage label: what a stable
    per-conversation cache salt needs, on both cpu paths."""

    async def test_on_the_chat_route(self) -> None:
        model = _Model()
        await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model)
        assert model.bindings == [(_CONVERSATION, True, "main")]

    async def test_on_the_agent_route_for_the_assistant(self) -> None:
        model = _Model()
        await _agent_turn("agentIdPlaceholder", {"query": KIT_Q1, "chatMode": "agent"}, model)
        assert model.bindings == [(_CONVERSATION, True, "main")]


class TestFirstStageUnderAFixedContext:
    async def _evidence_tokens(self, monkeypatch: pytest.MonkeyPatch, k: int) -> tuple[int, int]:
        from app.ai_mode.budget import TUNING_ENV

        monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"first_stage_k": k}}))
        asked: list[int] = []

        async def recording(**kwargs: Any) -> Any:  # noqa: ANN401
            asked.append(kwargs["limit"])
            return await fx.fake_prefetch(**kwargs)

        model = _Model()
        # As many readable candidates as the first stage asks for.
        many = [(vrid, i, "Retention detail sentence with units and dates. " * 8)
                for vrid in fx.RECORDS for i in range(k // len(fx.RECORDS) + 1)]
        with patch.object(fx, "PASSAGES", many[:k]):
            await _turn({"query": KIT_Q1, "chatMode": "internal_search"}, model, prefetch=recording)
        [human] = _humans(model.calls[0])
        return asked[0], estimate_tokens(human.split("\n\n", 1)[1])

    async def test_more_candidates_never_grow_the_prompt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        k50, evidence50 = await self._evidence_tokens(monkeypatch, 50)
        k100, evidence100 = await self._evidence_tokens(monkeypatch, 100)
        assert (k50, k100) == (50, 100)
        assert evidence50 <= CPU.evidence_tokens and evidence100 <= CPU.evidence_tokens


class _CpuConfigWithLongInstructions(_CpuConfig):
    async def _get(self, key: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if key == config_node_constants.SYSTEM_PROMPTS.value:
            # Past the instructions' own cap, so they are at it.
            return {"customSystemPrompt": "Always answer formally and name the sources at the end. " * 80}
        return await super()._get(key, *args, **kwargs)


class TestARealSizedCpuTurn:
    """History at its cap, evidence at its budget and a long question: the compacted history is never evicted, the
    prompt keeps within the cap with the fetch reserve still free, and the evidence is what shrinks (said in a log)."""

    def _history(self) -> list[dict[str, Any]]:
        # Two exchanges just under the history cap, so compaction keeps both.
        per_answer = (CPU.history_tokens - 10 - 2 * estimate_tokens(KIT_Q1)) // 2
        answer = ("The calibration log lists the reading, the deviation and the next due date. " * 60)[: per_answer * 4]
        return [
            {"role": "user_query", "content": KIT_Q1}, {"role": "bot_response", "content": answer},
            {"role": "user_query", "content": KIT_Q2}, {"role": "bot_response", "content": answer},
        ]

    @pytest.mark.parametrize("question_tokens", [34, 450])
    @pytest.mark.parametrize("config", [_CpuConfig, _CpuConfigWithLongInstructions], ids=["plain", "instructions"])
    async def test_history_survives_and_the_prompt_leaves_the_fetch_reserve(
        self, question_tokens: int, config: type, caplog: pytest.LogCaptureFixture, record_property: Any,  # noqa: ANN401
    ) -> None:
        question = (KIT_Q3 + " ") * max(1, question_tokens // estimate_tokens(KIT_Q3))
        big = [(vrid, i, "Calibration record line with values and units. " * 10) for vrid in fx.RECORDS for i in range(40)]
        history = self._history()
        model = _Model()
        with patch.object(fx, "PASSAGES", big), caplog.at_level(logging.INFO):
            await _turn({"query": question, "chatMode": "internal_search", "previousConversations": history},
                        model, config=config())
        call = model.calls[0]
        size = _prompt_tokens(call, model.tool_dicts[0])
        record_property("prompt_tokens", size)
        assert [m.type for m in call] == ["system", "human", "ai", "human", "ai", "human"]
        assert _humans(call)[:2] == [KIT_Q1, KIT_Q2]
        assert [_text(m) for m in call if m.type == "ai"] == [history[1]["content"], history[3]["content"]]
        assert "sliding_window: evicted" not in caplog.text
        assert size + CPU.fetch_tokens <= CPU.max_prompt_tokens
        evidence = estimate_tokens(_humans(call)[-1].split("\n\n", 1)[1])
        assert 0 < evidence <= CPU.evidence_tokens
        # Evidence gives way only as far as it must: it is at its budget (less one passage), or the prompt is full.
        assert evidence >= CPU.evidence_tokens - 200 or CPU.max_prompt_tokens - CPU.fetch_tokens - size <= 300
        if evidence < CPU.evidence_tokens - 200:
            assert "evidence.shrunk_for_prompt" in caplog.text


_THOUGHT = "The handbook says every 14 days; see https://wiki.example/retention for the table."


class _ThinkingModel(_Model):
    """Streams its thinking first, as a local server's `reasoning_content` reaches LangChain
    (`app.utils.local_chat_model.ChatOpenAI`), then the answer."""

    async def _astream(self, messages: list[BaseMessage], stop: list[str] | None = None,
                       run_manager: object = None, **kwargs: object) -> Any:  # noqa: ANN401
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk

        yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"reasoning_content": _THOUGHT}))
        async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
            yield chunk


class TestThinking:
    async def test_thinking_streams_as_reasoning_is_stored_and_is_never_the_answer(self) -> None:
        events = await _turn({"query": KIT_Q1, "chatMode": "internal_search", "reasoningEffort": "high"},
                             _ThinkingModel())
        live = "".join(e["delta"] for e in events.get("REASONING_MESSAGE_CONTENT", []))
        assert live == _THOUGHT
        result = events["RUN_FINISHED"][0]["result"]
        assert [turn["content"] for turn in result["reasoning"]] == [_THOUGHT]
        assert "14 days; see" not in result["answer"] and "wiki.example" not in result["answer"]
        assert all("wiki.example" not in e["delta"] for e in events.get("TEXT_MESSAGE_CONTENT", []))

    async def test_an_earlier_answers_thinking_is_never_sent_again(self) -> None:
        rows = [
            {"role": "user_query", "content": KIT_Q1},
            {"role": "bot_response", "content": "Every 14 days.",
             "reasoning": [{"content": "EARLIER-THOUGHT about the table"}],
             "parts": [{"type": "reasoning", "content": "EARLIER-THOUGHT part"}]},
        ]
        model = _Model()
        await _turn({"query": KIT_Q2, "chatMode": "internal_search", "previousConversations": rows}, model)
        sent = json.dumps([_text(m) for m in model.calls[0]])
        assert "EARLIER-THOUGHT" not in sent and "Every 14 days." in sent

    @pytest.mark.parametrize(("chosen", "built"), [(None, "none"), ("medium", "medium")])
    async def test_the_model_is_built_with_the_askers_choice_or_with_thinking_off(
        self, chosen: str | None, built: str | None,
    ) -> None:
        build = AsyncMock(return_value=(
            _Model(), {"provider": "openAICompatible", "isMultimodal": False, "contextLength": 32768}, {},
        ))
        body = {"query": KIT_Q1, "chatMode": "internal_search", **({"reasoningEffort": chosen} if chosen else {})}
        with (
            patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.api.routes.chatbot.get_llm_for_chat", new=build),
            patch("app.agents.chat_modes.setup.prefetch_retrieval", new=fx.fake_prefetch),
        ):
            response = await askAIStream(
                request=_request({"conversationId": _CONVERSATION, **body, **_TIME}),
                retrieval_service=_mock_retrieval_service(), graph_provider=_graph(),
                config_service=_CpuConfig(), cancellation_registry=_mock_cancellation_registry(),
            )
            await _drain(response)
        assert build.await_args.kwargs["reasoning_effort"] == built


class TestNoExtraWorkOffTheCompactProfiles:
    """Cloud and gpu_large (the standard profile) never measure evidence coverage, count placed tokens or map refs:
    the work the compact profiles add is skipped, not only its effect (the bytes are pinned by
    `test_chat_turn_off_compact_golden.py`)."""

    @pytest.mark.parametrize("mode", ["cloud", "gpu_large"])
    async def test_the_compact_work_is_not_done(self, mode: str) -> None:
        from app.agents.agent_loop import private_turn
        from tests.integration.test_chat_turn_off_compact_golden import _CASES, _CONFIGS
        from tests.integration.test_chat_turn_off_compact_golden import (
            _run as run_golden,
        )

        refs = private_turn.record_ids_for_refs
        mapped: list[list[str]] = []

        def recording(context: Any, ids: list[str]) -> Any:  # noqa: ANN401
            result = refs(context, ids)
            if result != (ids, []):
                mapped.append(ids)
            return result

        with (
            patch("app.agents.chat_modes.setup._shown_in_part", side_effect=AssertionError("coverage measured")),
            patch("app.ai_mode.tokens.estimate_tokens", side_effect=AssertionError("placed tokens counted")),
            patch.object(private_turn, "record_ids_for_refs", recording),
        ):
            sent = await run_golden(_CASES["list_request_fetches_by_ref"], _CONFIGS[mode])
        assert sent["model_calls"] == 3 and mapped == []


def _sized_prefetch(order: str, words: int, items: int = 90) -> Any:  # noqa: ANN401
    """Evidence from the action plan (A) and the audit report (B), ranked in ``order``, each passage about
    ``words`` words: 70 is about 140 tokens, 180 about 340, 260 about 470 (sizes a real retriever returns, which the
    short fixtures above do not)."""
    vocab = "obligation party clause notice term supplier buyer payment delivery audit control risk owner due".split()

    def text(prefix: str, i: int) -> str:
        return f"{prefix} {i}: " + " ".join(vocab[(i * 7 + k) % len(vocab)] for k in range(words)) + "."

    specs = {"A": ("rec-plan-0009", "Management Action Plan", "vr-plan", "Action"),
             "B": ("rec-audit-0010", "Internal Audit Report", "vr-audit", "Finding")}

    async def prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401
        mapper = kwargs.get("ref_mapper") or CitationRefMapper()
        next_block = {"A": 3, "B": 5}
        units = []
        for key in order:
            rid, name, vrid, prefix = specs[key]
            i = next_block[key]
            next_block[key] += 7
            units.append({"virtual_record_id": vrid, "block_index": i, "block_type": "text", "content": text(prefix, i),
                          "block_web_url": fx.build_block_web_url(fx.FRONTEND, rid, i),
                          "metadata": {"recordId": rid, "recordName": name}})
        records = {
            vrid: {"id": rid, "record_name": name, "origin": "UPLOAD", "virtual_record_id": vrid,
                   "frontend_url": fx.FRONTEND,
                   "block_containers": {"blocks": [{"index": i, "type": "text", "data": text(prefix, i)}
                                                   for i in range(items)], "block_groups": []}}
            for rid, name, vrid, prefix in specs.values()
        }
        return PrefetchResult(formatted_context="shown", final_results=units, virtual_record_id_to_result=records,
                              tool_records=list(records.values()), citation_ref_mapper=mapper, is_empty=False,
                              ranked_results=units)

    return prefetch


class TestRealSizedPassages:
    """Whole-document turns with passages of the sizes a real retriever returns: the evidence never drops to
    nothing, a server read never hides the second of two documents, and a fault in the read never fails the turn."""

    SUMMARY = "Summarize the management action plan."

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    @pytest.mark.parametrize("words", [70, 180, 260])
    @pytest.mark.parametrize("with_history", [False, True], ids=["first-turn", "history-at-cap"])
    @pytest.mark.parametrize("query", [SUMMARY, "Who owns action 3 in the management action plan?"])
    async def test_a_turn_always_shows_at_least_one_passage_and_fits(
        self, words: int, with_history: bool, query: str, record_property: Any,  # noqa: ANN401
    ) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, WHOLE_READ_NOTE

        history = TestARealSizedCpuTurn()._history() if with_history else []
        model = _Model()
        await _turn({"query": query, "chatMode": "internal_search", "previousConversations": history}, model,
                    prefetch=_sized_prefetch("AAAAA", words))
        human = _humans(model.calls[0])[-1]
        evidence = human.split(WHOLE_READ_NOTE)[0]
        size = _prompt_tokens(model.calls[0], model.tool_dicts[0])
        record_property("passages", evidence.count("<doc id="))
        record_property("prompt_tokens", size)
        assert evidence.count("<doc id=") >= 1, "never a turn with no evidence"
        assert size <= CPU.max_prompt_tokens
        if query == self.SUMMARY:
            # The record is read, or the model is told to read it: never neither.
            assert WHOLE_READ_NOTE in human or human.endswith(WHOLE_DOCUMENT_HINT)

    @pytest.mark.parametrize("words", [70, 180])
    @pytest.mark.parametrize(("query", "order"), [
        ("List all actions in the management action plan and all findings in the internal audit report.", "AABABB"),
        # A split no title word decides: unnamed, half the passages are not one document.
        ("Summarize the document.", "ABAB"),
        ("Summarize the document.", "AB"),
        ("Contrast the management action plan with the internal audit report.", "AAAAB"),
        ("Which is better, the management action plan or the internal audit report?", "AAAAB"),
        ("Summarize how the management action plan relates to the internal audit report.", "AAAAB"),
        ("Summarize the management action plan and the internal audit report side by side.", "AAAAB"),
    ])
    async def test_two_documents_or_a_split_are_never_read_as_one(self, words: int, query: str, order: str) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": query, "chatMode": "internal_search"}, model, prefetch=_sized_prefetch(order, words))
        assert WHOLE_READ_NOTE not in _humans(model.calls[0])[-1] and _RecordingGate.asked == []

    @pytest.mark.parametrize("order", ["ABAB", "AB", "ABBBB"])
    async def test_a_named_document_is_read_whatever_the_split(self, order: str) -> None:
        # The request names the plan and it is ranked first: it is read, and the audit report keeps its best passage.
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model, prefetch=_sized_prefetch(order, 180))
        human = _humans(model.calls[0])[-1]
        assert WHOLE_READ_NOTE in human and _RecordingGate.asked == [["rec-plan-0009"]]
        assert "Finding" in human.split(WHOLE_READ_NOTE)[0], "the audit report's best passage stays beside the read"

    async def test_a_clear_single_target_with_large_passages_is_read_beside_a_passage(self) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                    prefetch=_sized_prefetch("AAAAB", 180, items=300))
        human = _humans(model.calls[0])[-1]
        evidence, read = human.split(WHOLE_READ_NOTE)
        assert evidence.count("<doc id=") >= 1 and "[record continues;" in read
        assert "rec-plan-0009" not in human, "the read names the record by its ref"
        assert _RecordingGate.asked == [["rec-plan-0009"]] and len(model.calls) == 1

    async def test_a_fault_in_the_server_read_answers_from_the_evidence(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, WHOLE_READ_NOTE

        model = _Model()
        with (
            patch("app.utils.chat_helpers.record_to_message_content", side_effect=RuntimeError("render broke")),
            caplog.at_level(logging.WARNING),
        ):
            events = await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                                 prefetch=_sized_prefetch("AAAAA", 70, items=300))
        human = _humans(model.calls[0])[-1]
        assert "RUN_FINISHED" in events and WHOLE_READ_NOTE not in human and human.endswith(WHOLE_DOCUMENT_HINT)
        assert "<doc id=" in human
        from tests.support.log_capture import failure_line

        failure_line(caplog.records, "prefetch.private_whole_read_failed", "internal", logging.ERROR, "render broke")

    async def test_a_continuation_after_the_server_read_reads_on(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE

        class _Continue(_Model):
            def _next(self, messages: list[BaseMessage]) -> AIMessage:
                self.calls.append(list(messages))
                if len(self.calls) == 1:
                    ref = _DOC_REF.findall(_humans(messages)[-1])[0]
                    return AIMessage(content="", tool_calls=[
                        {"name": FETCH_TOOL, "args": {"record_ids": [ref], "start_block": 200}, "id": "c1"}])
                return AIMessage(content="Done.")

        model = _Continue()
        await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                    prefetch=_sized_prefetch("AAAAA", 70, items=300))
        tool = _text(model.calls[1][-1])
        assert REPEAT_WHOLE_READ_NOTE not in tool
        # The read starts at block 200 exactly: its first action is Action 200, and nothing before it is shown.
        first = re.search(r"Action (\d+):", tool)
        assert first is not None and first.group(1) == "200", tool[:300]
        assert "Action 199:" not in tool
        assert "rec-plan-0009" not in tool

    async def test_a_denied_fetch_by_ref_names_the_ref_not_the_record(self) -> None:
        class _Denied(_RecordingGate):
            async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
                from harness_core.knowledge.publications import ReadGrant

                _RecordingGate.asked.append(list(ids))
                return {rid: ReadGrant("denied") for rid in ids}

        class _Fetch(_Model):
            def _next(self, messages: list[BaseMessage]) -> AIMessage:
                self.calls.append(list(messages))
                if len(self.calls) == 1:
                    return AIMessage(content="", tool_calls=[
                        {"name": FETCH_TOOL, "args": {"record_ids": ["ref1"]}, "id": "c1"}])
                return AIMessage(content="Done.")

        model = _Fetch()
        with patch("app.utils.fetch_full_record.RecordReadGate", _Denied):
            await _turn({"query": "Who owns action 3 in the management action plan?", "chatMode": "internal_search"},
                        model, prefetch=_sized_prefetch("AB", 70))
        tool = _text(model.calls[1][-1])
        assert "rec-plan-0009" not in tool and "ref1" in tool and _RecordingGate.asked == [["rec-plan-0009"]]


def _shown_records(human: str) -> str:
    """The evidence's passages as record letters, in order (A: the plan, B: the audit report)."""
    from app.agents.chat_modes.setup import WHOLE_READ_NOTE

    blocks = human.split(WHOLE_READ_NOTE)[0].split("<doc ")[1:]
    return "".join("A" if 'title="Management Action Plan"' in "<doc " + b else "B" for b in blocks)


class TestServerReadKeepsTheOtherRecords:
    """A server read never hides a second record the retrieval gave a real share, falls back to the ordinary
    evidence when it reads nothing, and a whole-document turn without a read keeps the ordinary evidence."""

    SUMMARY = "Summarize the management action plan."

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    async def _human(self, query: str, order: str, words: int = 70) -> tuple[str, int]:
        model = _Model()
        await _turn({"query": query, "chatMode": "internal_search"}, model, prefetch=_sized_prefetch(order, words))
        return _humans(model.calls[0])[-1], len(model.calls)

    @pytest.mark.parametrize("words", [70, 180, 260])
    async def test_a_record_with_a_fifth_of_the_retrieval_keeps_its_best_passage_beside_the_read(
        self, words: int,
    ) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        human, _ = await self._human(self.SUMMARY, "AAAAAAABBB", words)
        assert WHOLE_READ_NOTE in human and _RecordingGate.asked == [["rec-plan-0009"]]
        assert "B" in _shown_records(human), "the audit report (30 % of the retrieval) is still shown"

    async def test_a_small_second_record_may_give_way_to_the_read(self) -> None:
        human, _ = await self._human(self.SUMMARY, "AAAAAAAAAB", 180)
        assert "B" not in _shown_records(human) and _RecordingGate.asked == [["rec-plan-0009"]]

    async def test_a_whole_document_turn_without_a_read_keeps_the_ordinary_evidence(self) -> None:
        # 60 % A but B more than half of A, and no title named: no target. The evidence is what a pinpoint question
        # gets, not shrunk.
        whole, _ = await self._human("Summarize the document.", "AABAB", 180)
        pinpoint, _ = await self._human("Who owns action 3 in the management action plan?", "AABAB", 180)
        assert _RecordingGate.asked == []
        assert _shown_records(whole) == _shown_records(pinpoint) and len(_shown_records(whole)) >= 3

    async def test_the_target_is_judged_on_the_whole_retrieval_not_its_first_passages(self) -> None:
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        # Unnamed: the first passage's record holds two of eight passages, so it is not the target.
        human, _ = await self._human("Summarize the document.", "AABBBBBB")
        assert WHOLE_READ_NOTE not in human and _RecordingGate.asked == []

    @pytest.mark.parametrize("words", [70, 180, 260])
    async def test_a_denied_read_falls_back_to_the_ordinary_evidence(self, words: int) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT, WHOLE_READ_NOTE

        class _Denied(_RecordingGate):
            async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
                from harness_core.knowledge.publications import ReadGrant

                _RecordingGate.asked.append(list(ids))
                return {rid: ReadGrant("denied") for rid in ids}

        from app.agents.chat_modes import setup as chat_setup

        recorded: set[str] = set()
        real_record_shown = chat_setup._record_shown

        def _record_shown(context: Any, prefetch: Any, units: Any, passages: Any, mapper: Any) -> None:  # noqa: ANN401
            recorded.update(passage.ref for passage in passages)
            real_record_shown(context, prefetch, units, passages, mapper)

        with patch("app.utils.fetch_full_record.RecordReadGate", _Denied), \
             patch.object(chat_setup, "_record_shown", _record_shown):
            denied, _ = await self._human(self.SUMMARY, "AAAAAAAA", words)
        # The same evidence a turn that never meant to read gets (a pinpoint question over the same retrieval).
        ordinary, _ = await self._human("Who owns action 3 in the management action plan?", "AAAAAAAA", words)
        assert _RecordingGate.asked[0] == ["rec-plan-0009"] and WHOLE_READ_NOTE not in denied
        assert denied.endswith(WHOLE_DOCUMENT_HINT)
        assert denied.count("<doc id=") == ordinary.count("<doc id=")
        # Every passage the fallback shows is recorded as read, not only those shown before the read was dropped.
        assert set(re.findall(r'<doc id="(ref\d+)"', denied)) <= recorded


class TestAPassageLargerThanTheShare:
    """A compact turn whose first passage is larger than its whole evidence share shows its start, trimmed and
    marked, under its ref; cloud and gpu_large keep what they did (`test_chat_turn_off_compact_golden.py`)."""

    @pytest.mark.parametrize("query", ["Who owns action 3 in the management action plan?",
                                       "Summarize the management action plan."])
    async def test_its_start_is_shown(self, query: str) -> None:
        model = _Model()
        with patch("app.utils.fetch_full_record.RecordReadGate", _OwnGate):
            await _turn({"query": query, "chatMode": "internal_search"}, model, prefetch=_sized_prefetch("AB", 900))
        human = _humans(model.calls[0])[-1]
        first = human.split("<doc ", 1)[1].split("</doc>", 1)[0]
        assert human.count("<doc id=") >= 1 and first.rstrip().endswith("…")
        assert re.match(r'id="ref\d+" title="Management Action Plan"', first)
        assert "Action 3:" in first
        assert _prompt_tokens(model.calls[0], model.tool_dicts[0]) <= CPU.max_prompt_tokens


class TestAReadOnlyWhereItFits:
    """A server read goes ahead only when the passages that must stay beside it fit an ordinary turn's evidence and
    leave the read at least an ordinary fetch; otherwise the turn is an ordinary one, with the hint."""

    SUMMARY = "Summarize the management action plan."

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    async def test_passages_that_must_stay_and_do_not_fit_mean_no_read(self, caplog: pytest.LogCaptureFixture) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT
        from tests.support.log_capture import logged_line

        # 470-token passages; A 60 %, the plan's best two lead an ordinary turn; B and C hold 20 % each and must stay
        # beside a read: three passages, more than the ordinary share holds.
        specs = "AAAAAABBCC"
        model = _Model()
        with caplog.at_level(logging.INFO):
            await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                        prefetch=_sized_prefetch_three(specs, 260))
        human = _humans(model.calls[0])[-1]
        assert _RecordingGate.asked == [] and human.endswith(WHOLE_DOCUMENT_HINT)
        # The record was chosen, then did not fit: the decision line says nothing was read.
        line = logged_line(caplog.records, logging.INFO, "private.whole_read_target")
        assert (line.target_record_id, line.read) == ("rec-plan-0009", False)

    async def test_no_room_for_a_useful_read_even_with_the_least_history_means_no_read(self) -> None:
        from app.agents.chat_modes.setup import WHOLE_DOCUMENT_HINT

        # A question of about 700 tokens beside 470-token passages and the last exchange: room for the evidence, not
        # for a read of at least an ordinary fetch.
        question = self.SUMMARY + " Include every owner, due date and evidence item, " * 60
        model = _Model()
        await _turn({"query": question, "chatMode": "internal_search",
                     "previousConversations": TestARealSizedCpuTurn()._history()}, model,
                    prefetch=_sized_prefetch("AAAAAAAA", 260))
        human = _humans(model.calls[0])[-1]
        assert _RecordingGate.asked == [] and human.endswith(WHOLE_DOCUMENT_HINT)
        assert human.count("<doc id=") >= 1

    async def test_a_record_named_by_an_alias_is_still_shown_beside_the_read(self) -> None:
        # The title rule cannot see "TW"; the audit report is among what an ordinary turn shows, so it stays.
        model = _Model()
        await _turn({"query": "Summarize the management action plan and the IAR.", "chatMode": "internal_search"},
                    model, prefetch=_sized_prefetch("AAAABAAAA", 70))
        human = _humans(model.calls[0])[-1]
        assert _RecordingGate.asked == [["rec-plan-0009"]]
        assert "B" in _shown_records(human)


def _sized_prefetch_three(order: str, words: int) -> Any:  # noqa: ANN401
    """`_sized_prefetch` with a third record (C, "Steering Committee Minutes")."""
    inner = _sized_prefetch(order.replace("C", "B"), words)

    async def prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401
        result = await inner(**kwargs)
        c_rid, c_name, c_vr = "rec-minutes-0011", "Steering Committee Minutes", "vr-minutes"
        units = list(result.final_results)
        for i, key in enumerate(order):
            if key == "C":
                unit = dict(units[i])
                unit.update({"virtual_record_id": c_vr, "block_web_url": fx.build_block_web_url(fx.FRONTEND, c_rid, i),
                             "metadata": {"recordId": c_rid, "recordName": c_name}})
                units[i] = unit
        records = {**result.virtual_record_id_to_result, c_vr: {
            **result.virtual_record_id_to_result["vr-audit"], "id": c_rid, "record_name": c_name, "virtual_record_id": c_vr,
        }}
        return PrefetchResult(formatted_context="shown", final_results=units, virtual_record_id_to_result=records,
                              tool_records=list(records.values()), citation_ref_mapper=result.citation_ref_mapper,
                              is_empty=False, ranked_results=units)

    return prefetch


def _three_exchanges() -> list[dict[str, Any]]:
    """Three earlier exchanges at the history cap, the last one a whole read of the plan."""
    per = (CPU.history_tokens - 60) // 3
    answer = ("The plan lists each action with its owner, its due date and the evidence it needs. " * 80)[: per * 4]
    return [
        {"role": "user_query", "content": "What is the audit about?"}, {"role": "bot_response", "content": "OLDEST " + answer},
        {"role": "user_query", "content": "Who wrote it?"}, {"role": "bot_response", "content": "MIDDLE " + answer},
        {"role": "user_query", "content": "Summarize the management action plan."},
        {"role": "bot_response", "content": "LATEST " + answer},
    ]


class TestTheHistoryGivesWayForTheRead:
    """With the history at its cap, a server read still happens: older turns give way (oldest first), the last
    exchange stays whole (the last two when the request leans on the conversation), and the evidence keeps what it
    must. A turn that does not read replays its history unchanged."""

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    # Records of about 3,400 tokens: past one read, within twice it, so the read is in order and fills its room.
    @pytest.mark.parametrize(("words", "items"), [(70, 25), (180, 10), (260, 7)])
    async def test_a_read_at_the_history_cap(self, words: int, items: int, record_property: Any) -> None:  # noqa: ANN401
        from app.agents.chat_modes.setup import WHOLE_READ_NOTE

        model = _Model()
        await _turn({"query": "List every action in the internal audit report.", "chatMode": "internal_search",
                     "previousConversations": _three_exchanges()}, model,
                    prefetch=_sized_prefetch("BBBBBBBA", words, items=items))
        call = model.calls[0]
        human = _humans(call)[-1]
        read = human.split(WHOLE_READ_NOTE)[1] if WHOLE_READ_NOTE in human else ""
        size = _prompt_tokens(call, model.tool_dicts[0])
        record_property("read_tokens", estimate_tokens(read))
        record_property("prompt_tokens", size)
        assert _RecordingGate.asked == [["rec-audit-0010"]] and len(model.calls) == 1
        # The read is cut at whole blocks of 140-470 tokens; its room is what the history gave up.
        assert estimate_tokens(read) >= 500
        assert size <= CPU.max_prompt_tokens
        replayed = [_text(m) for m in call if m.type == "ai"]
        assert replayed and replayed[-1].startswith("LATEST"), "the last exchange stays whole"
        assert not any(r.startswith("OLDEST") for r in replayed), "the oldest turn gave way first"
        assert human.split(WHOLE_READ_NOTE)[0].count("<doc id=") >= 1

    async def test_a_follow_up_that_leans_on_the_conversation_keeps_the_last_two_exchanges(self) -> None:
        model = _Model()
        await _turn({"query": "And list every finding in that report too.", "chatMode": "internal_search",
                     "previousConversations": _three_exchanges()}, model,
                    prefetch=_sized_prefetch("BBBBBBBA", 180, items=300))
        replayed = [_text(m) for m in model.calls[0] if m.type == "ai"]
        assert [r.split(" ", 1)[0] for r in replayed][-2:] == ["MIDDLE", "LATEST"]

    @pytest.mark.parametrize("request_text", [
        "aur us report mein findings bhi batao",
        "उसमें section 3 के बारे में बताओ",
    ])
    async def test_a_hindi_or_hinglish_follow_up_keeps_the_last_two_exchanges(self, request_text: str) -> None:
        # Judged a whole-document request here, so the server reads and the history gives way.
        model = _Model()
        with patch("app.modules.agents.record_escalation.policy.needs_whole_document", return_value=True):
            await _turn({"query": request_text, "chatMode": "internal_search",
                         "previousConversations": _three_exchanges()}, model,
                        prefetch=_sized_prefetch("BBBBBBBA", 180, items=300))
        replayed = [_text(m).split(" ", 1)[0] for m in model.calls[0] if m.type == "ai"]
        assert _RecordingGate.asked == [["rec-audit-0010"]]
        assert replayed == ["MIDDLE", "LATEST"]

    async def test_a_follow_up_without_a_read_replays_the_whole_history(self) -> None:
        model = _Model()
        await _turn({"query": "And what about section 3?", "chatMode": "internal_search",
                     "previousConversations": _three_exchanges()}, model,
                    prefetch=_sized_prefetch("AAAAAAAA", 180, items=300))
        replayed = [_text(m).split(" ", 1)[0] for m in model.calls[0] if m.type == "ai"]
        assert _RecordingGate.asked == [] and replayed == ["OLDEST", "MIDDLE", "LATEST"]

    async def test_a_denied_read_gets_its_history_back(self) -> None:
        class _Denied(_RecordingGate):
            async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
                from harness_core.knowledge.publications import ReadGrant

                _RecordingGate.asked.append(list(ids))
                return {rid: ReadGrant("denied") for rid in ids}

        model = _Model()
        with patch("app.utils.fetch_full_record.RecordReadGate", _Denied):
            await _turn({"query": "List every action in the internal audit report.", "chatMode": "internal_search",
                         "previousConversations": _three_exchanges()}, model,
                        prefetch=_sized_prefetch("BBBBBBBA", 180, items=300))
        replayed = [_text(m).split(" ", 1)[0] for m in model.calls[0] if m.type == "ai"]
        assert _RecordingGate.asked and replayed == ["OLDEST", "MIDDLE", "LATEST"]


class TestThePartialAnswerNote:
    """A whole-document answer read from part of a record ends with the fixed note: the sections read and that a
    full-document answer needs a GPU AI mode; an answer from the whole record has none."""

    SUMMARY = "Summarize the management action plan."

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    async def test_a_partial_read_says_how_much_was_read_and_what_a_full_answer_needs(self) -> None:
        model = _Model()
        events = await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                             prefetch=_sized_prefetch("AAAAAAAA", 70, items=60))
        last = events["RUN_FINISHED"][0]["result"]["answer"].rstrip().splitlines()[-1]
        assert _RecordingGate.asked == [["rec-plan-0009"]]
        assert re.fullmatch(
            r"_This answer covers only the parts of the document that were read \(\d+ of 60 sections of “Management Action Plan”\)\. "
            r"A full-document answer for a long file needs a GPU AI mode\._", last,
        ), last

    async def test_the_read_decision_is_logged_with_ids_and_counts_only(self, caplog: pytest.LogCaptureFixture) -> None:
        from tests.support.log_capture import logged_line

        model = _Model()
        with caplog.at_level(logging.INFO):
            await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                        prefetch=_sized_prefetch("AAAAAAAB", 70, items=6))
        line = logged_line(caplog.records, logging.INFO, "private.whole_read_target")
        assert (line.reason, line.target_record_id, line.read, line.passages, line.records, line.target_passages) == (
            "named", "rec-plan-0009", True, 8, 2, 7,
        )
        rendered = line.getMessage() + " " + " ".join(str(v) for v in vars(line).values())
        assert "Management Action Plan" not in rendered and self.SUMMARY not in rendered

    async def test_an_answer_from_the_whole_record_has_no_note(self) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE

        model = _Model()
        events = await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                             prefetch=_sized_prefetch("AAAAAAAA", 70, items=6))
        assert _RecordingGate.asked == [["rec-plan-0009"]], "the whole record was read"
        assert PARTIAL_ANSWER_NOTE not in events["RUN_FINISHED"][0]["result"]["answer"]

    async def test_a_neighbour_shown_in_part_beside_a_whole_read_adds_no_note(self) -> None:
        # Live: a short charter read to its end, with other records' best passages beside it, still ended "This
        # answer covers only the parts of the document that were read". The note is about the document asked about.
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE

        model = _Model()
        events = await _turn({"query": self.SUMMARY, "chatMode": "internal_search"}, model,
                             prefetch=_sized_prefetch("AAAAAAAB", 70, items=6))
        assert _RecordingGate.asked == [["rec-plan-0009"]], "the whole record was read"
        assert "Finding" in _humans(model.calls[0])[-1], "the audit report's passage is beside the read, in part"
        assert PARTIAL_ANSWER_NOTE not in events["RUN_FINISHED"][0]["result"]["answer"]


class TestHindiWholeDocumentRequests:
    """A Devanagari or Hinglish summary or list request is a whole-document request on a cpu turn: it gets the server
    read and the note, as the English one does."""

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    @pytest.mark.parametrize("request_text", [
        "प्रबंधन कार्य योजना का पूरा सारांश दो",
        "management action plan ke saare actions batao",
    ])
    async def test_it_gets_the_read_and_the_note(self, request_text: str) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE

        model = _Model()
        events = await _turn({"query": request_text, "chatMode": "internal_search"}, model,
                             prefetch=_sized_prefetch("AAAAAAAA", 70, items=60))
        assert _RecordingGate.asked == [["rec-plan-0009"]] and len(model.calls) == 1
        assert events["RUN_FINISHED"][0]["result"]["answer"].rstrip().splitlines()[-1].startswith(PARTIAL_ANSWER_NOTE)


class TestHindiPinpointQuestionsStayOrdinary:
    """A Hindi, Hinglish or English pinpoint question that shares a word with a whole-document request ("पूरा नाम",
    "har mahine", "pure profit") is an ordinary turn on cpu: no read, no note, the whole history replayed."""

    @pytest.fixture(autouse=True)
    def _gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
        # A list of this test's own, put back at teardown: the class attribute is shared by every test.
        monkeypatch.setattr(_RecordingGate, "asked", [])
        with patch("app.utils.fetch_full_record.RecordReadGate", _RecordingGate):
            yield

    @pytest.mark.parametrize("request_text", [
        "प्रबंधक का पूरा नाम क्या है?",
        "हर महीने बैठक किस दिन होती है?",
        "सारांश किसने लिखा?",
        "sab se pehle kya hua",
        "poore saal ka budget kitna hai",
        "What is the pure profit margin in Q3?",
        "Who chairs the SAB committee?",
    ])
    async def test_no_read_no_note_full_history(self, request_text: str) -> None:
        from app.agents.agent_loop.private_turn import PARTIAL_ANSWER_NOTE

        model = _Model()
        events = await _turn({"query": request_text, "chatMode": "internal_search",
                              "previousConversations": _three_exchanges()}, model,
                             prefetch=_sized_prefetch("AAAAAAAA", 70, items=60))
        replayed = [_text(m).split(" ", 1)[0] for m in model.calls[0] if m.type == "ai"]
        assert _RecordingGate.asked == []
        assert PARTIAL_ANSWER_NOTE not in events["RUN_FINISHED"][0]["result"]["answer"]
        assert replayed == ["OLDEST", "MIDDLE", "LATEST"]


class TestTheNoteCountsWhatIsShown:
    async def test_after_a_denied_read_the_note_counts_the_restored_evidence(self) -> None:
        class _Denied(_RecordingGate):
            async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
                from harness_core.knowledge.publications import ReadGrant

                return {rid: ReadGrant("denied") for rid in ids}

        model = _Model()
        with patch("app.utils.fetch_full_record.RecordReadGate", _Denied):
            events = await _turn({"query": "Summarize the management action plan.", "chatMode": "internal_search"},
                                 model, prefetch=_sized_prefetch("AAAAAAAA", 70, items=90))
        shown = _shown_records(_humans(model.calls[0])[-1]).count("A")
        last = events["RUN_FINISHED"][0]["result"]["answer"].rstrip().splitlines()[-1]
        assert f"({shown} of 90 sections of “Management Action Plan”)" in last, (shown, last)
