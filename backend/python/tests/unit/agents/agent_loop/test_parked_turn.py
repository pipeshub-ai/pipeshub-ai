"""`parked_turn`: a turn that stopped for the person (an approval card or an ask-user question) is
kept as the model had it and put back, in place of the history's summarised copy, for the request
that answers it."""
from __future__ import annotations

import copy
import re
from types import SimpleNamespace
from typing import Any

from app.agent_loop_lib.context.manager import ContextManager
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop.factory import inject_ask_user_question_resume
from app.utils.chat_helpers import CitationRefMapper
from app.utils.citations import (
    EARLIER_TURN_REF,
    normalize_citations_and_chunks_for_agent,
)
from tests.support.config_double import bridge_cas_class
from tests.unit.agents.adapter.conftest import make_context

_QUESTION = "Create a page in Testspace, then ask me whether to add a footer comment"
_PAGE = "Created page 98765 in space TS."
_KEY = "/services/agents/parked-turns/conv-1/user-1"
_CREATE = ToolCall(id="c1", name="mcp_atlassian_createConfluencePage", arguments={"title": "Plan"})


def _ask(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name="internaltools__ask_user_question", arguments={"questions": [{"question": "Comment?"}]})


class _Store:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int | None] = {}

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False, *, keep_in_cache: bool = True) -> Any:  # noqa: ANN401
        return copy.deepcopy(self.values.get(key, default))

    async def set_config(self, key: str, value: Any, *, ttl_seconds: int | None = None, keep_in_cache: bool = True) -> bool:  # noqa: ANN401
        self.values[key] = copy.deepcopy(value)
        self.ttls[key] = ttl_seconds
        return True

bridge_cas_class(_Store)


def _context(store: _Store, **overrides: Any) -> Any:  # noqa: ANN401
    return make_context(config_service=store, conversation_id="conv-1", **overrides)


async def _history(*messages: Message) -> ContextManager:
    history = ContextManager()
    for message in messages:
        await history.add(message)
    return history


def _as_the_model_had_it(page: str = _PAGE) -> list[Message]:
    return [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE]),
        ToolMessage(content=page, tool_call_id="c1"),
        AssistantMessage(content="", tool_calls=[_ask("q1")]),
        ToolMessage(content='{"questions": ["Comment?"]}', tool_call_id="q1"),
    ]


def _as_the_history_has_it() -> list[Message]:
    """The next request's copy of the same turn: each result only as its summary."""
    return [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE]),
        ToolMessage(content="Plan", tool_call_id="c1"),
        AssistantMessage(content="", tool_calls=[_ask("q1")]),
        ToolMessage(content="Asked 1 question", tool_call_id="q1"),
    ]


async def _keep_question(store: _Store, run: list[Message] | None = None) -> None:
    agent = SimpleNamespace(
        context=await _history(*(run or _as_the_model_had_it())), visible_tools={"mcp_atlassian_createConfluencePage"},
    )
    await parked_turn.keep_question(_context(store), agent)  # type: ignore[arg-type]


async def test_an_answered_question_carries_on_with_the_turn_as_the_model_had_it() -> None:
    store = _Store()
    await _keep_question(store)
    context = _context(store)
    agent = SimpleNamespace(context=await _history(*_as_the_history_has_it()))

    await parked_turn.restore_question(context, agent.context)
    await inject_ask_user_question_resume(agent, 'User selections:\n1. "Comment?" → yes')  # type: ignore[arg-type]

    messages = await agent.context.messages()
    assert any(isinstance(m, ToolMessage) and m.content == _PAGE for m in messages)
    assert isinstance(messages[-1], ToolMessage) and messages[-1].tool_call_id == "q1" and "yes" in messages[-1].content
    assert context.tool_state[parked_turn.VISIBLE_TOOLS] == ["mcp_atlassian_createConfluencePage"]
    assert store.ttls[_KEY] == parked_turn.QUESTION_TTL_SECONDS


async def test_an_earlier_answer_in_the_history_is_not_taken_for_the_question() -> None:
    """The history keeps each answer to a question as a user message; the turn still starts at the
    person's question, so the calls before that answer aren't there twice."""
    store = _Store()
    run = [
        *_as_the_model_had_it()[:3],
        AssistantMessage(content="", tool_calls=[_ask("q0")]),
        ToolMessage(content='{"status": "answered"}', tool_call_id="q0"),
        *_as_the_model_had_it()[3:],
    ]
    await _keep_question(store, run)
    history = await _history(
        *_as_the_history_has_it()[:3],
        AssistantMessage(content="", tool_calls=[_ask("q0")]),
        ToolMessage(content="Asked 1 question", tool_call_id="q0"),
        UserMessage(content='User selections:\n1. "Which space?" → Testspace'),
        *_as_the_history_has_it()[3:],
    )

    await parked_turn.restore_question(_context(store), history)

    messages = await history.messages()
    assert [c.id for m in messages if isinstance(m, AssistantMessage) for c in m.tool_calls or []] == ["c1", "q0", "q1"]
    assert [m.content for m in messages if isinstance(m, UserMessage)] == [_QUESTION]


async def test_someone_elses_answer_gets_no_turn() -> None:
    store = _Store()
    await _keep_question(store)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, user_id="user-2"), history, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


async def test_an_answer_from_another_workspace_gets_no_turn() -> None:
    store = _Store()
    await _keep_question(store)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, org_id="org-2"), history, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


async def test_a_later_question_does_not_get_an_earlier_turn() -> None:
    store = _Store()
    await _keep_question(store)
    later = [*_as_the_history_has_it()[:3], AssistantMessage(content="", tool_calls=[_ask("q2")])]

    assert await parked_turn.restore(_context(store), await _history(*later), call_id="q2") is None


async def test_one_record_answers_an_approval_and_a_question_from_the_same_run() -> None:
    store = _Store()
    context = _context(store)
    agent = SimpleNamespace(visible_tools=set(), context=await _history(
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE, _ask("q1")]),
        ToolMessage(content="Waiting for your approval to run createConfluencePage on Atlassian.", tool_call_id="c1"),
        ToolMessage(content='{"questions": ["Comment?"]}', tool_call_id="q1"),
    ))

    await parked_turn.keep(context, agent, call_id="c1", ttl_seconds=60)  # type: ignore[arg-type]
    await parked_turn.keep_question(context, agent)  # type: ignore[arg-type]

    assert store.values[_KEY]["callIds"] == ["c1", "q1"]
    assert store.ttls[_KEY] == parked_turn.QUESTION_TTL_SECONDS
    copy_of_the_turn = [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[_CREATE, _ask("q1")]),
        ToolMessage(content="Waiting for your approval to run createConfluencePage on Atlassian.", tool_call_id="c1"),
        ToolMessage(content="Asked 1 question", tool_call_id="q1"),
    ]
    for call_id in ("c1", "q1"):
        assert await parked_turn.restore(_context(store), await _history(*copy_of_the_turn), call_id=call_id) == []


async def test_a_turn_the_history_no_longer_carries_is_never_put_back() -> None:
    """Its reply was removed, or blanked because the person can't read what it used any more: the
    kept turn would bring that back."""
    store = _Store()
    await _keep_question(store)
    blanked = await _history(UserMessage(content=_QUESTION), AssistantMessage(content="This answer used content you can no longer access."))

    assert await parked_turn.restore(_context(store), blanked, call_id="q1") is None
    assert not any(isinstance(m, ToolMessage) for m in await blanked.messages())


async def test_a_long_result_is_kept_cut() -> None:
    store = _Store()
    await _keep_question(store, _as_the_model_had_it(page="x" * 30_000))

    kept_result = store.values[_KEY]["messages"][1]["content"]
    assert kept_result.endswith("[result cut]") and len(kept_result) < 21_000


async def test_an_unreadable_kept_turn_is_one_line_without_its_content(caplog) -> None:
    store = _Store()
    await _keep_question(store)
    store.values[_KEY]["messages"][0] = {"role": "user", "content": {"words": "the person's own words"}}

    with caplog.at_level("DEBUG", logger=parked_turn.logger.name):
        assert await parked_turn.restore(_context(store), await _history(*_as_the_history_has_it()), call_id="q1") is None

    (record,) = [r for r in caplog.records if r.getMessage() == "parked_turn.read_failed"]
    assert getattr(record, "error_type", None) and getattr(record, "error_message", None) is None
    assert "the person's own words" not in (record.exc_text or "") + str(vars(record))


async def test_each_person_in_a_conversation_keeps_their_own_turn() -> None:
    store = _Store()
    await _keep_question(store)
    other = SimpleNamespace(context=await _history(*_as_the_model_had_it(page="Created page 11111.")), visible_tools=set())
    await parked_turn.keep_question(_context(store, user_id="user-2"), other)  # type: ignore[arg-type]

    for user_id, page in (("user-1", _PAGE), ("user-2", "Created page 11111.")):
        history = await _history(*_as_the_history_has_it())
        assert await parked_turn.restore(_context(store, user_id=user_id), history, call_id="q1") is not None
        assert next(m.content for m in await history.messages() if isinstance(m, ToolMessage)) == page


async def test_a_turn_kept_under_the_old_conversation_key_still_carries_on() -> None:
    store = _Store()
    await _keep_question(store)
    store.values["/services/agents/parked-turns/conv-1"] = store.values.pop(_KEY)
    history = await _history(*_as_the_history_has_it())

    assert await parked_turn.restore(_context(store, user_id="user-2"), history, call_id="q1") is None
    assert await parked_turn.restore(_context(store), history, call_id="q1") == ["mcp_atlassian_createConfluencePage"]
    assert any(isinstance(m, ToolMessage) and m.content == _PAGE for m in await history.messages())


class _Recording:
    """A request label that keeps which tool results it was told are covered by earlier rows."""

    labels = True

    def __init__(self) -> None:
        self.covered: list[str] = []

    def history_results(self, call_ids: Any) -> None:  # noqa: ANN401
        self.covered.extend(call_ids)


async def test_the_results_put_back_are_covered_as_the_historys_own_are() -> None:
    """The run that asked called a silent tool on its way (`c0`, the stub of a tool the asker hasn't connected): it
    shows in no step, so the history's copy of the turn holds none for it. Put back for the answer, that result is the
    earlier run's, whose row the answer names as a parent: the label is told so, as it is of the history's own results,
    so it stays complete."""
    from app.modules.agents.privacy.ledger import bind_ledger

    store = _Store()
    stub = ToolCall(id="c0", name="slack__not_connected", arguments={})
    run = [
        UserMessage(content=_QUESTION),
        AssistantMessage(content="", tool_calls=[stub]),
        ToolMessage(content="Slack: not connected (the user can connect it).", tool_call_id="c0"),
        *_as_the_model_had_it()[1:],
    ]
    await _keep_question(store, run)
    history = await _history(*_as_the_history_has_it())
    ledger = _Recording()

    with bind_ledger(ledger):  # type: ignore[arg-type]
        await parked_turn.restore_question(_context(store), history)

    restored = [m.tool_call_id for m in await history.messages() if isinstance(m, ToolMessage)]
    assert restored == ["c0", "c1", "q1"]
    assert sorted(ledger.covered) == ["c0", "c1", "q1"]


async def test_nothing_is_said_covered_when_nothing_is_put_back() -> None:
    from app.modules.agents.privacy.ledger import bind_ledger

    store = _Store()
    await _keep_question(store)
    ledger = _Recording()
    # Someone else's answer: their turn is never put back, so none of its results are covered by this request.
    history = await _history(*_as_the_history_has_it())
    with bind_ledger(ledger):  # type: ignore[arg-type]
        await parked_turn.restore_question(_context(store, user_id="someone-else"), history)
    assert ledger.covered == []


# A run that looked a record up, then asked to fetch a web page and stopped on the approval card.
_RECORD = "https://app.example/record/rec-heron/preview#blockIndex=0"
_UNSHOWN = "https://app.example/record/rec-other/preview#blockIndex=4"
_WIKI = "https://en.wikipedia.org/wiki/Heron"
_WIKI_BLOCKS = [f"{_WIKI}#:~:text=Human%20interaction", f"{_WIKI}#:~:text=Herons%20are"]
_ASKED = "Look up who owns project Heron, then quote the first sentence of the Wikipedia page on herons."
_SEARCH = ToolCall(id="s1", name="knowledgegraph__search", arguments={"query": "who owns project Heron"})
_FETCH = ToolCall(id="f1", name="dynamic__fetch_url", arguments={"url": _WIKI})
_WAITING = "Waiting for your approval to run Open a web page."


async def _stopped_on_the_card(store: _Store) -> str:
    """The run before the card, as the model had it: the record's block under its ref, which the model cited too.
    Returns that ref, as its request numbered it."""
    first = _context(store)
    mapper = first.tool_state["citation_ref_mapper"] = CitationRefMapper()
    ref = mapper.get_or_create_ref(_RECORD)
    mapper.get_or_create_ref(_UNSHOWN)
    # What the search read, as the request holds it: the record's block, and one the turn never cites.
    first.tool_state["final_results"] = [
        {"block_web_url": _RECORD, "content": "Project Heron's owner is Mira Holt.", "virtual_record_id": "vr-heron",
         "metadata": {"recordId": "rec-heron", "orgId": "org-1"}},
        {"block_web_url": _UNSHOWN, "content": "Something else.", "virtual_record_id": "vr-other", "metadata": {}},
    ]
    first.tool_state["virtual_record_id_to_result"] = {"vr-heron": {"record_name": "Heron plan", "origin": "UPLOAD", "id": "rec-heron"}}
    agent = SimpleNamespace(visible_tools=set(), context=await _history(
        UserMessage(content=_ASKED),
        AssistantMessage(content="", tool_calls=[_SEARCH]),
        ToolMessage(content=f"[{ref}] Project Heron's owner is Mira Holt.", tool_call_id="s1"),
        AssistantMessage(content=f"The owner is Mira Holt [source]({ref}). Now the page.", tool_calls=[_FETCH]),
        ToolMessage(content=_WAITING, tool_call_id="f1"),
    ))
    await parked_turn.keep(first, agent, call_id="f1", ttl_seconds=60)  # type: ignore[arg-type]
    return ref


async def _the_card_as_the_history_has_it() -> ContextManager:
    return await _history(
        UserMessage(content=_ASKED),
        AssistantMessage(content="", tool_calls=[_SEARCH]),
        ToolMessage(content="Found 1 result", tool_call_id="s1"),
        AssistantMessage(content="", tool_calls=[_FETCH]),
        ToolMessage(content=_WAITING, tool_call_id="f1"),
    )


def _shown(messages: list[Message], call_id: str) -> str:
    return next(m.content for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == call_id)


async def test_a_kept_turn_keeps_what_its_refs_stood_for_and_no_other() -> None:
    store = _Store()
    ref = await _stopped_on_the_card(store)

    assert store.values[_KEY]["refs"] == {ref: _RECORD}


async def test_after_the_card_a_fact_from_the_record_never_cites_the_page_the_card_fetched() -> None:
    """The answer to the card is a new request, which numbers its refs afresh, and the allowed call runs before the turn
    is put back: the page's blocks take the numbers the record's ref had. Each ref of the turn put back still stands for
    what it stood for, so the fact the model took from the record cites the record (here nothing: this request has
    none of its blocks), and the fact from the page cites the page."""
    store = _Store()
    earlier = await _stopped_on_the_card(store)
    second = _context(store)
    mapper = second.tool_state["citation_ref_mapper"] = CitationRefMapper()
    page = [mapper.get_or_create_ref(url) for url in _WIKI_BLOCKS]
    assert earlier in page
    history = await _the_card_as_the_history_has_it()

    assert await parked_turn.restore(second, history, call_id="f1") == []

    messages = await history.messages()
    (record_ref,) = re.findall(r"\[(ref\d+)\]", _shown(messages, "s1"))
    assert mapper.ref_to_url[record_ref] == _RECORD
    said = next(m for m in messages if isinstance(m, AssistantMessage) and m.text)
    assert said.text == f"The owner is Mira Holt [source]({record_ref}). Now the page."
    # The model cites each fact by the ref it was shown it under.
    answer = f"Project Heron's owner is Mira Holt [source]({record_ref}).\n\"Herons are long-legged birds.\" [source]({page[1]})"
    text, citations = normalize_citations_and_chunks_for_agent(
        answer, [], virtual_record_id_to_result={}, records=[], ref_to_url=mapper.ref_to_url,
        web_records=[{"url": url, "content": "Herons are long-legged birds.", "title": "Heron - Wikipedia"} for url in _WIKI_BLOCKS],
    )
    owner, quote = text.split("\n")
    assert "Mira Holt" in owner and "](" not in owner
    assert quote.endswith(f"[1]({_WIKI_BLOCKS[1]})")
    assert [c["metadata"]["webUrl"] for c in citations] == [_WIKI_BLOCKS[1]]


async def test_after_the_card_the_fact_from_the_record_cites_the_record_from_the_block_the_turn_kept() -> None:
    """The turn kept the block each of its refs cites, for the citations alone. The answering
    request read none of the record, yet the fact from it cites it; the request's own results stay as they were."""
    store = _Store()
    await _stopped_on_the_card(store)
    kept = store.values[_KEY]["cited"]
    assert [b["block_web_url"] for b in kept] == [_RECORD]
    assert kept[0]["metadata"]["recordName"] == "Heron plan" and kept[0]["metadata"]["recordId"] == "rec-heron"

    from app.agents.agent_loop.hooks.citations import CitationCollector

    second = _context(store)
    mapper = second.tool_state["citation_ref_mapper"] = CitationRefMapper()
    page = [mapper.get_or_create_ref(url) for url in _WIKI_BLOCKS]
    own = [{"block_web_url": _WIKI_BLOCKS[0], "content": "Herons and people.", "metadata": {}}]
    second.tool_state["final_results"] = list(own)
    history = await _the_card_as_the_history_has_it()
    assert await parked_turn.restore(second, history, call_id="f1") == []
    (record_ref,) = re.findall(r"\[(ref\d+)\]", _shown(await history.messages(), "s1"))

    collector = CitationCollector(second)
    assert second.tool_state["final_results"] == own, "the request's own results are never added to"
    answer = f"Project Heron's owner is Mira Holt [source]({record_ref}).\n\"Herons are long-legged birds.\" [source]({page[1]})"
    text, citations = normalize_citations_and_chunks_for_agent(
        answer, collector.final_results, virtual_record_id_to_result={}, records=[], ref_to_url=mapper.ref_to_url,
        web_records=[{"url": url, "content": "Herons are long-legged birds.", "title": "Heron - Wikipedia"} for url in _WIKI_BLOCKS],
    )
    owner, quote = text.split("\n")
    assert owner == f"Project Heron's owner is Mira Holt [1]({_RECORD})."
    assert quote.endswith(f"[2]({_WIKI_BLOCKS[1]})")
    assert citations[0]["metadata"]["recordId"] == "rec-heron"
    assert citations[0]["content"] == "Project Heron's owner is Mira Holt."


async def test_a_turn_put_back_that_stops_again_keeps_the_blocks_its_earlier_refs_cite() -> None:
    """The answering request reads none of the record, and its run stops on a second card. The turn is kept again
    with the block the record's ref cites, which this request holds only as what the turn put back kept."""
    store = _Store()
    await _stopped_on_the_card(store)
    second = _context(store)
    second.tool_state["citation_ref_mapper"] = CitationRefMapper()
    second.tool_state["final_results"] = []
    history = await _the_card_as_the_history_has_it()
    assert await parked_turn.restore(second, history, call_id="f1") == []
    parked_turn.carried_on(second, len(await history.messages()))
    again = ToolCall(id="f2", name="dynamic__fetch_url", arguments={"url": _WIKI})
    await history.add(AssistantMessage(content="", tool_calls=[again]))
    await history.add(ToolMessage(content=_WAITING, tool_call_id="f2"))

    await parked_turn.keep(second, SimpleNamespace(visible_tools=set(), context=history), call_id="f2", ttl_seconds=60)  # type: ignore[arg-type]

    kept = store.values[_KEY]
    assert sorted(kept["callIds"]) == ["f2"]
    assert [b["block_web_url"] for b in kept["cited"]] == [_RECORD]
    assert kept["cited"][0]["content"] == "Project Heron's owner is Mira Holt."


async def test_a_turn_too_large_with_its_cited_blocks_is_kept_without_them() -> None:
    store = _Store()
    first = _context(store)
    mapper = first.tool_state["citation_ref_mapper"] = CitationRefMapper()
    ref = mapper.get_or_create_ref(_RECORD)
    first.tool_state["final_results"] = [{"block_web_url": _RECORD, "content": "x" * 950_000, "metadata": {}}]
    agent = SimpleNamespace(visible_tools=set(), context=await _history(
        UserMessage(content=_ASKED),
        AssistantMessage(content=f"Owner [source]({ref}).", tool_calls=[_FETCH]),
        ToolMessage(content=_WAITING, tool_call_id="f1"),
    ))
    await parked_turn.keep(first, agent, call_id="f1", ttl_seconds=60)  # type: ignore[arg-type]
    assert store.values[_KEY]["refs"] == {ref: _RECORD}
    assert "cited" not in store.values[_KEY]


async def test_a_turn_put_back_before_this_request_numbered_anything_starts_its_refs() -> None:
    store = _Store()
    await _stopped_on_the_card(store)
    second = _context(store)
    history = await _the_card_as_the_history_has_it()

    await parked_turn.restore(second, history, call_id="f1")

    assert second.tool_state["citation_ref_mapper"].ref_to_url == {"ref1": _RECORD}
    assert _shown(await history.messages(), "s1") == "[ref1] Project Heron's owner is Mira Holt."


async def test_a_turn_kept_before_refs_were_cites_nothing_of_what_it_showed() -> None:
    store = _Store()
    await _stopped_on_the_card(store)
    del store.values[_KEY]["refs"]
    second = _context(store)
    mapper = second.tool_state["citation_ref_mapper"] = CitationRefMapper()
    for url in _WIKI_BLOCKS:
        mapper.get_or_create_ref(url)
    history = await _the_card_as_the_history_has_it()

    await parked_turn.restore(second, history, call_id="f1")

    assert _shown(await history.messages(), "s1") == f"[{EARLIER_TURN_REF}] Project Heron's owner is Mira Holt."
    assert mapper.ref_to_url == {"ref1": _WIKI_BLOCKS[0], "ref2": _WIKI_BLOCKS[1]}


async def test_a_turn_whose_refs_cannot_be_carried_is_not_put_back(monkeypatch) -> None:
    import app.utils.citations as citations

    def _broken(*_: Any) -> str:  # noqa: ANN401
        raise ValueError("the turn's own words")

    store = _Store()
    await _stopped_on_the_card(store)
    monkeypatch.setattr(citations, "carry_request_refs", _broken)
    history = await _the_card_as_the_history_has_it()

    assert await parked_turn.restore(_context(store), history, call_id="f1") is None
    assert _shown(await history.messages(), "s1") == "Found 1 result"


async def test_a_ref_the_kept_results_cut_split_is_never_carried_as_a_shorter_one() -> None:
    store = _Store()
    first = _context(store)
    mapper = first.tool_state["citation_ref_mapper"] = CitationRefMapper()
    for n in range(12):
        mapper.get_or_create_ref(f"https://app.example/record/rec-{n + 1}/preview#blockIndex=0")
    page = "x" * (20_000 - len("[ref1")) + "[ref12] the twelfth record."
    agent = SimpleNamespace(visible_tools=set(), context=await _history(
        UserMessage(content=_ASKED),
        AssistantMessage(content="", tool_calls=[_SEARCH]),
        ToolMessage(content=page, tool_call_id="s1"),
        AssistantMessage(content="", tool_calls=[_FETCH]),
        ToolMessage(content=_WAITING, tool_call_id="f1"),
    ))
    await parked_turn.keep(first, agent, call_id="f1", ttl_seconds=60)  # type: ignore[arg-type]
    assert store.values[_KEY]["refs"] == {}
    history = await _the_card_as_the_history_has_it()

    await parked_turn.restore(_context(store), history, call_id="f1")

    assert _shown(await history.messages(), "s1").endswith(f"[{EARLIER_TURN_REF}…\n[result cut]")


# ---- a chat others read: its history gives the earlier replies' text alone (Node's `answersOnlyTurns`) ----------

_ROOM_WAITING = "Waiting for your approval to run createConfluencePage on Atlassian."


def _in_the_room(store: _Store, ref: str = "participant_1") -> Any:  # noqa: ANN401
    """A room turn's context: `parked_turn` reads only the sender's name in the history from the collaboration block."""
    context = _context(store)
    context.extensions["collaboration"] = SimpleNamespace(currentSenderRef=ref)
    return context


async def _kept_in_the_room(store: _Store) -> None:
    """Dana's run as the model had it: the page created, then a call that stopped on its approval card."""
    agent = SimpleNamespace(visible_tools={"mcp_atlassian_createConfluencePage"}, context=await _history(
        UserMessage(content=f"[participant_1]: {_QUESTION}"),
        AssistantMessage(content="", tool_calls=[ToolCall(id="c0", name="mcp_atlassian_getSpaces", arguments={})]),
        ToolMessage(content="Spaces: TS (id 77).", tool_call_id="c0"),
        AssistantMessage(content="", tool_calls=[_CREATE]),
        ToolMessage(content=_ROOM_WAITING, tool_call_id="c1"),
    ))
    await parked_turn.keep(_in_the_room(store), agent, call_id="c1", ttl_seconds=60)  # type: ignore[arg-type]


def _bobs_rows() -> list[Message]:
    return [UserMessage(content="[participant_2]: what is on the board today?"), AssistantMessage(content="Two items.")]


async def test_in_a_chat_others_read_the_turn_goes_back_in_place_of_the_persons_own_waiting_reply() -> None:
    """The history has Dana's reply as its text alone, then Bob's turn: her turn goes back in place of that reply, and
    Bob's rows stay as the history gives them."""
    store = _Store()
    await _kept_in_the_room(store)
    history = await _history(
        UserMessage(content=f"[participant_1]: {_QUESTION}"),
        AssistantMessage(content=_ROOM_WAITING),
        *_bobs_rows(),
    )

    assert await parked_turn.restore(_in_the_room(store), history, call_id="c1") == ["mcp_atlassian_createConfluencePage"]

    messages = await history.messages()
    assert [type(m).__name__ for m in messages] == [
        "UserMessage", "AssistantMessage", "ToolMessage", "AssistantMessage", "ToolMessage", "UserMessage", "AssistantMessage",
    ]
    assert messages[2].content == "Spaces: TS (id 77)." and messages[4].tool_call_id == "c1"
    assert [m.content for m in messages[5:]] == [m.content for m in _bobs_rows()]


async def test_someone_elses_waiting_reply_is_never_replaced() -> None:
    """The same waiting line after Bob's question is Bob's turn: nothing of Dana's goes there."""
    store = _Store()
    await _kept_in_the_room(store)
    history = await _history(UserMessage(content="[participant_2]: make the plan page"), AssistantMessage(content=_ROOM_WAITING))

    assert await parked_turn.restore(_in_the_room(store), history, call_id="c1") is None
    assert not any(isinstance(m, ToolMessage) for m in await history.messages())


async def test_a_waiting_reply_blanked_since_gets_nothing_back() -> None:
    """Blanked because Dana can't read what her turn used any more: the reply no longer waits, so nothing goes back."""
    store = _Store()
    await _kept_in_the_room(store)
    history = await _history(
        UserMessage(content=f"[participant_1]: {_QUESTION}"),
        AssistantMessage(content="You can't see this answer. It used content you don't have access to."),
        *_bobs_rows(),
    )

    assert await parked_turn.restore(_in_the_room(store), history, call_id="c1") is None
    assert not any(isinstance(m, ToolMessage) for m in await history.messages())


async def test_another_cards_waiting_reply_is_not_taken_for_this_one() -> None:
    store = _Store()
    await _kept_in_the_room(store)
    history = await _history(
        UserMessage(content=f"[participant_1]: {_QUESTION}"),
        AssistantMessage(content="Waiting for your approval to run deletePage on Atlassian."),
    )

    assert await parked_turn.restore(_in_the_room(store), history, call_id="c1") is None


async def test_a_turn_kept_in_parts_goes_back_only_where_its_copies_are() -> None:
    """A turn carried on once had other people's rows between its parts: with no copy to place them by, it stays out."""
    store = _Store()
    await _kept_in_the_room(store)
    store.values[_KEY]["parts"] = [2, 2]
    history = await _history(
        UserMessage(content=f"[participant_1]: {_QUESTION}"), AssistantMessage(content=_ROOM_WAITING), *_bobs_rows(),
    )

    assert await parked_turn.restore(_in_the_room(store), history, call_id="c1") is None
