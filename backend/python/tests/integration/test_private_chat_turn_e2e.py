"""A chat turn in Private CPU mode, through `POST /chat/stream`, with everything below the route real and the model
scripted: what the model is sent (prompt, tools, layout, size), what earlier turns it is given, which citations the
answer keeps, and that every model call carries its conversation.
"""

from __future__ import annotations

import json
import logging
import re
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
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - a fixture, used by name

pytestmark = pytest.mark.usefixtures("loop_caller_verified")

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
        assert isinstance(call[0], SystemMessage) and call[0].content == COMPACT_SYSTEM_PROMPT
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
    async def test_each_fact_of_a_passage_of_several_blocks_cites_its_own_block(self) -> None:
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
        assert system.content == f"{COMPACT_SYSTEM_PROMPT}\n\n## Workspace instructions\nAnswer in British English."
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
        assert model.calls[0][0].content == COMPACT_SYSTEM_PROMPT
        assert {t["name"] for t in model.tool_dicts[0]} <= {SEARCH_TOOL, FETCH_TOOL}
        assert "<doc id=" in _humans(model.calls[0])[-1]

    async def test_a_built_agent_is_refused_with_its_code(self) -> None:
        from fastapi import HTTPException

        model = _Model()
        with pytest.raises(HTTPException) as refused:
            await _agent_turn("agent-key-1", {"query": KIT_Q1, "chatMode": "quick"}, model)
        assert refused.value.status_code == 403 and refused.value.detail["reasonCode"] == "AI_MODE_AGENTS_OFF"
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
