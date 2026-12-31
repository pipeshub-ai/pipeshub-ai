"""Long lists the server writes into an answer (``server_lists``): complete, once, in pieces, and never by a made-up marker."""

# ruff: noqa: ANN202, ANN401 - stand-ins for the product's own signatures

from __future__ import annotations

import logging
import re
from typing import Any

import pytest

from app.agent_loop_lib.core.context import CancellationToken
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    TextPart,
    ToolCall,
    UserMessage,
)
from app.agent_loop_lib.core.responses import ModelResponse, StopReason
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent
from app.agent_loop_lib.core.usage_source import llm_usage_source
from app.agent_loop_lib.transport.base import LLMTransport
from app.agents.agent_loop.server_lists import (
    MAX_ROWS_IN_ANSWER,
    SERVER_LISTS_KEY,
    SERVER_WRITTEN_LISTS_ENV_VAR,
    ServerLists,
    ServerListTransport,
    offer_list,
    open_server_lists,
    plain_cell,
    with_server_lists,
    without_list_offer,
)
from harness_core.kernel.agent.tool_loop import (
    RESULT_PREVIEW_CHARS,
    _result_preview,  # pyright: ignore[reportPrivateUsage]
)
from tests.support.log_capture import assert_not_logged, failure_line


def _row(i: int, **fields: Any) -> dict[str, Any]:
    return {"record_id": f"r{i}", "title": f"[ENG-{i}] Rework part {i}", "type": "TICKET", "item_type": "SUB_ISSUE",
            "status": "In Progress", "priority": "HIGH", "due": "2026-12-19", "labels": ["a", "b"],
            "people": {"assignee": ["Ann Example"]}, "indexed": True, **fields}


class _Run:
    """One run: its lists, and which rows were cited, in the order they were asked for."""

    def __init__(self) -> None:
        self.lists = ServerLists()
        self.state: dict[str, Any] = {SERVER_LISTS_KEY: self.lists}
        self.cited: list[str] = []
        self.pieces: list[int] = []

    def offer(self, rows: list[dict[str, Any]], *, total: int | None = None, uncited: tuple[str, ...] = ()) -> str:
        async def cite(views: list[dict[str, Any]]) -> dict[str, str]:
            self.pieces.append(len(views))
            ids = [v["record_id"] for v in views if v["record_id"] not in uncited]
            self.cited += ids
            return {i: f"ref{i[1:]}" for i in ids}

        return offer_list(self.state, rows=rows, record_ids=[r["record_id"] for r in rows], total=total or len(rows),
                          view=lambda r: r, cite=cite)

    def handle(self, n: int = 1) -> str:
        return f"L{n}-{self.lists.token}"


class _Model(LLMTransport):
    """Writes each reply in the pieces given."""

    def __init__(self, *replies: list[str], truncated: tuple[int, ...] = (), on_piece: Any = None) -> None:
        self._replies = list(replies)
        self._truncated = truncated
        self._on_piece = on_piece
        self.calls = 0
        self.seen: list[Any] = []

    provider = "fake"
    model_name = "fake-model"

    def _response(self, text: str) -> ModelResponse:
        cut = self.calls - 1 in self._truncated
        return ModelResponse(message=AssistantMessage(content=[TextPart(text=text)], truncated=cut),
                             stop_reason=StopReason.MAX_TOKENS if cut else StopReason.END_TURN, model="fake-model")

    async def complete(self, messages, *args, **kwargs):
        self.calls += 1
        return self._response("".join(self._replies[self.calls - 1]))

    async def complete_structured(self, *args, **kwargs):
        raise NotImplementedError

    async def stream(self, messages, *args, **kwargs):
        self.calls += 1
        self.seen.append(messages)
        pieces = self._replies[self.calls - 1]
        for i, piece in enumerate(pieces):
            if self._on_piece:
                self._on_piece(i)
            yield TextDeltaEvent(delta=piece)
        yield StreamCompleteEvent(response=self._response("".join(pieces)))


async def _read(transport: LLMTransport, messages: list[Any] | None = None) -> tuple[list[str], ModelResponse]:
    deltas, end = [], []
    async for event in transport.stream(messages or [UserMessage(content="list them")]):
        (deltas if isinstance(event, TextDeltaEvent) else end).append(getattr(event, "delta", event))
    assert len(end) == 1
    return deltas, end[0].response


async def _answer(run: _Run, *pieces: str, token: CancellationToken | None = None) -> tuple[list[str], str]:
    deltas, response = await _read(ServerListTransport(_Model(list(pieces)), run.lists, token))
    # What was streamed is what is kept, letter for letter.
    assert "".join(deltas) == response.message.text
    return deltas, response.message.text


def _rows_in(text: str) -> list[str]:
    return re.findall(r"\]\(ref(\d+)\) ?\|", text) or re.findall(r"\(ref(\d+)\)", text)


# ── offered or not ────────────────────────────────────────────────────


@pytest.mark.parametrize("n", [1, 5, 10])
def test_a_short_list_is_left_to_the_model(n) -> None:
    run = _Run()
    assert run.offer([_row(i) for i in range(n)]) == ""
    assert not run.lists.kept


def test_no_rows_are_offered_as_nothing() -> None:
    run = _Run()
    assert run.offer([]) == ""


def test_a_run_without_lists_is_offered_nothing() -> None:
    async def cite(_):
        return {}
    assert offer_list({}, rows=[_row(i) for i in range(60)], record_ids=[], total=60, view=lambda r: r, cite=cite) == ""


def test_the_offer_names_the_handle_the_number_and_the_columns_these_rows_fill() -> None:
    run = _Run()
    offer = run.offer([_row(i) for i in range(56)])
    assert f"[[list {run.handle()} | title=Title | status=Status]]" in offer
    assert "Listing these 56 records" in offer
    assert "Columns you may use: key, title, type, item_type, status, priority, due, labels, assignee." in offer
    assert "An answer holds" not in offer


def test_a_list_longer_than_an_answer_says_how_to_go_on() -> None:
    offer = _Run().offer([_row(i) for i in range(2000)])
    assert "the first 500 rows" in offer
    assert offer.endswith("add | from=501")


def test_the_switch_is_off_unless_it_is_set(monkeypatch) -> None:
    monkeypatch.delenv(SERVER_WRITTEN_LISTS_ENV_VAR, raising=False)
    state: dict[str, Any] = {}
    assert open_server_lists(state) is None
    assert state == {}
    monkeypatch.setenv(SERVER_WRITTEN_LISTS_ENV_VAR, "true")
    assert open_server_lists(state) is state[SERVER_LISTS_KEY]

    def factory() -> LLMTransport:
        return _Model([])
    assert with_server_lists(factory, None, None) is factory


# ── the rows ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("n", [11, 13, 50, 51, 175, 500])
async def test_every_row_is_written_once_in_order(n) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(n)])
    deltas, text = await _answer(run, f"There are {n} tickets.\n\n", f"[[list {run.handle()} | title=Title | status=Status]]")
    assert _rows_in(text) == [str(i) for i in range(n)]
    assert text.startswith(f"There are {n} tickets.\n\n| Title | Status |\n|---|---|\n| [ENG-0] Rework part 0 [source](ref0) | In Progress |\n")
    assert text.endswith(" |")  # whole, and the number is said above: no count below
    assert max(run.pieces) <= 50
    assert len(deltas) == 1 + (n + 49) // 50


async def test_the_columns_and_headings_are_the_model_s_and_the_values_the_tool_s() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(11)])
    _, text = await _answer(run, f"11\n\n[[list {run.handle()} | key=Vorgang | title=Titel | item_type=Art | priority=Priorität"
                                 " | due=Fällig am | assignee=Zugewiesen an | labels=Labels | url=Link]]")
    head, rule, first, *_ = text.split("\n\n")[1].splitlines()
    assert head == "| Vorgang | Titel | Art | Priorität | Fällig am | Zugewiesen an | Labels |"
    assert rule == "|---|---|---|---|---|---|---|"
    assert first == "| ENG-0 [source](ref0) | Rework part 0 | Sub issue | High | 2026-12-19 | Ann Example | a, b |"


@pytest.mark.parametrize(("columns", "row"), [
    ("status=S | title=T | key=K", "| In Progress | Rework part 0 | ENG-0 [source](ref0) |"),
    ("status=S | title=T", "| In Progress | [ENG-0] Rework part 0 [source](ref0) |"),
    ("status=S | due=D", "| In Progress [source](ref0) | 2026-12-19 |"),
])
async def test_the_citation_stands_behind_what_names_the_record(columns: str, row: str) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(11)])
    _, text = await _answer(run, f"11\n\n[[list {run.handle()} | {columns}]]")
    assert row in text.splitlines()


async def test_a_marker_without_columns_shows_title_and_status() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(11)])
    _, text = await _answer(run, f"11:\n[[list {run.handle()}]]")
    assert "11:\n\n| Title | Status |" in text


async def test_a_field_a_row_does_not_hold_is_a_dash() -> None:
    run = _Run()
    rows = [_row(i) for i in range(11)]
    del rows[3]["due"]
    rows[4]["priority"] = "UNKNOWN"
    run.offer(rows)
    _, text = await _answer(run, f"11\n\n[[list {run.handle()} | key=Key | due=Due | priority=Priority]]")
    assert "| ENG-3 [source](ref3) | – | High |" in text
    assert "| ENG-4 [source](ref4) | 2026-12-19 | – |" in text


async def test_two_lists_stand_each_in_its_place() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    run.offer([_row(i) for i in range(100, 115)])
    _, text = await _answer(run, f"## 15 done\n\n[[list {run.handle(2)} | key=Key]]\n\n## 12 open\n\n[[list {run.handle(1)} | key=Key]]\n\nThat is all.")
    first, second = text.split("## 12 open")
    assert _rows_in(first) == [str(i) for i in range(100, 115)]
    assert _rows_in(second) == [str(i) for i in range(12)]
    assert text.endswith("|\n\nThat is all.")


async def test_the_same_list_is_written_once() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    marker = f"[[list {run.handle()} | key=Key]]"
    _, text = await _answer(run, f"12:\n\n{marker}\n\nAgain:\n\n{marker}\n")
    assert _rows_in(text) == [str(i) for i in range(12)]
    assert "[[" not in text


# ── the limit, and what is said about it ──────────────────────────────


async def test_2000_rows_are_cut_at_500_and_say_so() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(2000)])
    _, text = await _answer(run, f"The first 500 of 2,000:\n\n[[list {run.handle()} | key=Key]]\n\nShall I go on?")
    assert len(_rows_in(text)) == MAX_ROWS_IN_ANSWER
    assert text.endswith("|\n\n1–500 / 2000\n\nShall I go on?")


async def test_the_next_rows_are_written_from_where_the_answer_stopped() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(620)])
    _, text = await _answer(run, f"The rest:\n\n[[list {run.handle()} | key=Key | from=501]]")
    assert _rows_in(text) == [str(i) for i in range(500, 620)]
    assert text.endswith("\n\n501–620 / 620")


async def test_one_answer_holds_500_rows_of_all_its_lists_together() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(300)])
    run.offer([_row(i) for i in range(1000, 1300)])
    run.offer([_row(i) for i in range(3000, 3020)])
    _, text = await _answer(run, *(f"[[list {run.handle(n)} | key=Key]]\n\n" for n in (1, 2, 3)))
    assert len(_rows_in(text)) == 500
    assert "1–200 / 300" in text
    assert "0 / 20" in text


async def test_a_row_without_its_citation_is_not_written_and_the_count_says_so() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(20)], uncited=("r7", "r8"))
    _, text = await _answer(run, f"There are 20:\n\n[[list {run.handle()} | key=Key]]")
    assert "ENG-7" not in text
    assert text.endswith("\n\n18 / 20")


async def test_rows_that_cannot_be_cited_at_all_leave_no_empty_table(caplog) -> None:
    run = _Run()
    rows = [_row(i) for i in range(20)]

    async def cite(_):
        raise RuntimeError(rows[1]["title"])

    offer_list(run.state, rows=rows, record_ids=[], total=20, view=lambda r: r, cite=cite)
    with caplog.at_level(logging.INFO):
        _, text = await _answer(run, f"There are 20:\n\n[[list {run.handle()} | key=Key]]")
    assert text == "There are 20:\n\n0 / 20"
    failure_line(caplog.records, "answer_list.not_cited", "internal", logging.ERROR, *(r["title"] for r in rows))
    assert_not_logged(caplog.records, *(r["title"] for r in rows))


async def test_a_list_that_could_not_be_cited_is_written_where_it_is_asked_for_again() -> None:
    run, calls = _Run(), 0

    async def cite(views: list[dict[str, Any]]) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {} if calls == 1 else {v["record_id"]: f"ref{v['record_id'][1:]}" for v in views if v["record_id"] != "r7"}

    rows = [_row(i) for i in range(20)]
    offer_list(run.state, rows=rows, record_ids=[], total=20, view=lambda r: r, cite=cite)
    marker = f"[[list {run.handle()} | key=Key]]\n\n"
    _, text = await _answer(run, marker, "Again:\n\n", marker, "And again:\n\n", marker, "Done.")
    assert _rows_in(text) == [str(i) for i in range(20) if i != 7]
    # Once each: the third marker finds the one row that has no citation, and says nothing.
    assert text.startswith("0 / 20\n\nAgain:") and text.endswith("19 / 20\n\nAnd again:\n\n\n\nDone.")


def test_a_column_only_a_late_row_holds_can_be_asked_for() -> None:
    run = _Run()
    rows = [_row(i, people={"assignee": ["Ann Example"]} if i > 50 else {}) for i in range(60)]
    assert "assignee" in run.offer(rows)


@pytest.mark.parametrize(("above", "below"), [
    ("There are 12 tickets", ""), ("There are 14 tickets", "\n\n12 / 12"), ("These are all", ""), ("कुल १२ टिकट", ""),
])
async def test_a_number_above_that_is_another_is_set_right_below(above, below) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    _, text = await _answer(run, f"{above}\n\n[[list {run.handle()} | key=Key]]")
    assert text.rsplit("|", 1)[1] == below


# ── the stream ────────────────────────────────────────────────────────


@pytest.mark.parametrize("size", [1, 2, 3, 7, 11, 40])
async def test_no_part_of_a_marker_is_ever_shown(size) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    whole = f"I found **12 tickets** [see [1]]:\n\n[[list {run.handle()} | key=Key | title=Title [short] | status=Status]]\n\nDone [[ok]] a[0]."
    deltas, text = await _answer(run, *(whole[i:i + size] for i in range(0, len(whole), size)))
    shown = ""
    for delta in deltas:
        shown += delta
        assert "[[l" not in shown
    assert text.startswith("I found **12 tickets** [see [1]]:\n\n| Key | Title [short] | Status |\n|---|---|---|\n")
    assert text.endswith("|\n\nDone [[ok]] a[0].")
    assert len(_rows_in(text)) == 12


async def test_the_words_before_the_marker_are_not_held_back() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    seen: list[int] = []
    transport = ServerListTransport(_Model(["I ", "found ", "12 ", "tickets:\n\n", "[[list ", f"{run.handle()} | key=Key]]"], on_piece=seen.append), run.lists, None)
    got = [
        (seen[-1], event.delta) async for event in transport.stream([UserMessage(content="x")])
        if isinstance(event, TextDeltaEvent)
    ]
    assert got[:4] == [(0, "I "), (1, "found "), (2, "12 "), (3, "tickets:\n\n")]
    assert got[4][0] == 5


@pytest.mark.parametrize("text", [
    "Plain words, [a link](https://example.com/x) and [source](ref3).",
    "```bash\nif [[ -f x ]]; then echo [[list]]; fi\n```\n", "[[", "[", "[[list ", "a [[list L1", "[[Wiki page]] and [[list of things]]",
    "[1](https://example.com) | x | [[1]]\n\n---\nConfidence: High",
])
@pytest.mark.parametrize("size", [1, 5, 1000])
async def test_every_other_answer_is_byte_for_byte_what_the_model_wrote(text, size) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    _, got = await _answer(run, *(text[i:i + size] for i in range(0, len(text), size)))
    assert got == text


async def test_a_run_that_was_offered_no_list_passes_the_model_s_events_on_as_they_are() -> None:
    run = _Run()
    events = [TextDeltaEvent(delta="[[list L1-0000 | key=Key]]"), StreamCompleteEvent(response=ModelResponse(message=AssistantMessage(content=[TextPart(text="x")])))]

    class Inner(_Model):
        async def stream(self, *args, **kwargs):
            for event in events:
                yield event

    got = [e async for e in ServerListTransport(Inner(), run.lists, None).stream([])]
    assert all(a is b for a, b in zip(got, events, strict=True))


async def test_text_right_behind_the_marker_starts_its_own_paragraph() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    _, text = await _answer(run, f"12: [[list {run.handle()} | key=Key]] And", " more.")
    assert text.startswith("12: \n\n| Key |")
    assert text.endswith("|\n\n And more.")


# ── stopped, cut off, continued ───────────────────────────────────────


async def test_stop_while_the_rows_are_written_keeps_what_was_shown() -> None:
    run = _Run()
    token = CancellationToken()
    run.offer([_row(i) for i in range(500)])
    transport = ServerListTransport(_Model([f"500:\n\n[[list {run.handle()} | key=Key]]", "\n\nnever"]), run.lists, token)
    shown, end = "", None
    async for event in transport.stream([UserMessage(content="x")]):
        if isinstance(event, TextDeltaEvent):
            shown += event.delta
            if "ENG-60" in shown:
                token.cancel()
        else:
            end = event.response
    assert end.stop_reason == StopReason.CANCELLED
    assert end.message.text == shown
    assert _rows_in(shown) == [str(i) for i in range(100)]
    assert "never" not in shown


async def test_a_marker_cut_off_with_the_reply_is_written_when_the_model_goes_on() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    model = _Model(["12 tickets:\n\n", f"[[list {run.handle()} | ke"], [f"[[list {run.handle()} | key=Key]]", "\n\nDone."], truncated=(0,))
    transport = ServerListTransport(model, run.lists, None)
    deltas, first = await _read(transport)
    assert "".join(deltas) == first.message.text == "12 tickets:\n\n"
    assert first.message.truncated
    more, second = await _read(transport, [UserMessage(content="x"), first.message, UserMessage(content="go on", injected=True)])
    whole = first.message.text + "".join(more)
    assert whole.startswith("12 tickets:\n\n| Key |\n|---|\n| ENG-0 [source](ref0) |\n")
    assert whole.endswith("|\n\nDone.")
    assert second.message.text == "".join(more)


async def test_the_model_s_limit_after_a_list_loses_no_row() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(175)])
    model = _Model([f"175:\n\n[[list {run.handle()} | key=Key]]\n\nThe first of th"], ["em is urgent."], truncated=(0,))
    transport = ServerListTransport(model, run.lists, None)
    deltas, first = await _read(transport)
    more, _ = await _read(transport, [UserMessage(content="x"), first.message])
    whole = "".join([*deltas, *more])
    assert len(_rows_in(whole)) == 175
    assert whole.endswith("The first of them is urgent.")


async def test_agents_side_by_side_go_on_from_their_own_reply() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(300)])
    run.offer([_row(i) for i in range(1000, 1012)])
    long, short = (f"[[list {run.handle(n)} | key=Key]]" for n in (1, 2))
    one = ServerListTransport(_Model([f"One:\n\n{long}\n\nAnd"], [f" more {long}{short}"], truncated=(0,)), run.lists, None)
    two = ServerListTransport(_Model([f"Two:\n\n{short}\n\nAnd"], [f" more {long}{short}"], truncated=(0,)), run.lists, None)
    first, other = (await _read(one))[1].message, (await _read(two))[1].message
    assert len(_rows_in("".join((await _read(one, [UserMessage(content="x"), first]))[0]))) == 12
    assert len(_rows_in("".join((await _read(two, [UserMessage(content="x"), other]))[0]))) == 300


async def test_a_reply_cut_off_before_its_first_word_hands_its_rows_to_no_other_reply() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    marker = f"[[list {run.handle()} | key=Key]]"
    one = ServerListTransport(_Model([f"One:\n\n{marker}\n\nAnd"], [""], [marker], truncated=(0, 1)), run.lists, None)
    messages: list[Any] = [UserMessage(content="x")]
    for shown in (12, 0):
        deltas, response = await _read(one, messages)
        assert len(_rows_in("".join(deltas))) == shown
        messages = [*messages, response.message]
    fresh = ServerListTransport(_Model([marker]), run.lists, None)
    assert len(_rows_in("".join((await _read(fresh))[0]))) == 12
    assert _rows_in("".join((await _read(one, messages))[0])) == []


async def test_agents_that_go_on_with_the_same_words_keep_their_own_rows() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    run.offer([_row(i) for i in range(1000, 1012)])
    both = "".join(f"[[list {run.handle(n)} | key=Key]]" for n in (1, 2))
    agents = [ServerListTransport(_Model([f"[[list {run.handle(n)} | key=Key]]\n\nAnd"], [" so"], [both], truncated=(0, 1)), run.lists, None)
              for n in (1, 2)]
    asked: list[list[Any]] = [[UserMessage(content="x")], [UserMessage(content="x")]]
    for _ in range(2):
        for agent, messages in zip(agents, asked, strict=True):
            messages.append((await _read(agent, messages))[1].message)
    rows = [{int(n) for n in _rows_in("".join((await _read(a, m))[0]))} for a, m in zip(agents, asked, strict=True)]
    assert rows == [set(range(1000, 1012)), set(range(12))]


async def test_a_reply_that_goes_on_and_is_taken_back_leaves_the_first_part_as_it_was() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    again = f"[[list {run.handle()} | key=Key]]"
    transport = ServerListTransport(_Model(["Tickets:\n\n"], [again], [again], truncated=(0,)), run.lists, None)
    first = (await _read(transport))[1].message
    for _ in range(2):
        assert len(_rows_in("".join((await _read(transport, [UserMessage(content="x"), first]))[0]))) == 12


async def test_a_reply_taken_back_takes_its_list_with_it() -> None:
    """The stream broke behind the table, or a tool call followed it: the reply the reader gets writes the list anew."""
    run = _Run()
    run.offer([_row(i) for i in range(300)])
    marker = f"300:\n\n[[list {run.handle()} | key=Key]]"
    transport = ServerListTransport(_Model([marker], [marker]), run.lists, None)
    for _ in range(2):
        assert len(_rows_in("".join((await _read(transport))[0]))) == 300


async def test_a_list_written_before_the_limit_is_not_written_again_behind_it() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(300)])
    run.offer([_row(i) for i in range(1000, 1300)])
    marker = f"[[list {run.handle(1)} | key=Key]]"
    model = _Model([f"300:\n\n{marker}\n\nAnd"], [f" again {marker}\n\n[[list {run.handle(2)} | key=Key]]"], truncated=(0,))
    transport = ServerListTransport(model, run.lists, None)
    deltas, first = await _read(transport)
    more, _ = await _read(transport, [UserMessage(content="x"), first.message])
    rows = _rows_in("".join([*deltas, *more]))
    assert rows == [str(i) for i in [*range(300), *range(1000, 1200)]]
    assert "".join(more).endswith("1–200 / 300")


async def test_stop_in_the_last_piece_of_a_reply_is_a_stopped_reply() -> None:
    run = _Run()
    token = CancellationToken()
    run.offer([_row(i) for i in range(200)])
    transport = ServerListTransport(_Model([f"200:\n\n[[list {run.handle()} | key=Key"]), run.lists, token)
    end = None
    async for event in transport.stream([UserMessage(content="x")]):
        if isinstance(event, TextDeltaEvent):
            token.cancel()
        else:
            end = event.response
    assert end.stop_reason == StopReason.CANCELLED


@pytest.mark.parametrize("end", ["", "]", " ", " | title=Title"])
async def test_a_marker_the_model_did_not_close_is_still_a_list(end) -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    _, text = await _answer(run, f"12:\n\n[[list {run.handle()} | key=Key{end}")
    assert len(_rows_in(text)) == 12
    assert "[[" not in text


# ── only this run's lists, only its answer ────────────────────────────


@pytest.mark.parametrize("marker", ["[[list L1-0000 | key=Key]]", "[[list L2-{token} | key=Key]]", "[[list {token} | key=Key]]", "[[LIST L1-{token}]]"])
async def test_a_marker_that_names_no_list_of_this_run_is_text(marker) -> None:
    run = _Run()
    run.lists.token = "7f3a"
    run.offer([_row(i) for i in range(12)])
    typed = marker.format(token="7f3a")
    _, text = await _answer(run, f"You wrote {typed}.")
    assert text == f"You wrote {typed}."
    assert run.cited == []


async def test_a_title_that_holds_a_marker_makes_no_list_and_cannot_know_the_run() -> None:
    run = _Run()
    rows = [_row(i) for i in range(12)]
    rows[0]["title"] = f"[[list {run.handle()} | key=Key]]"  # even with the run's own characters
    run.offer(rows)
    _, text = await _answer(run, f"12:\n\n[[list {run.handle()} | title=Title]]")
    assert len(_rows_in(text)) == 12
    assert "[[list" not in text
    assert len({ServerLists().token for _ in range(20)}) > 10


async def test_a_summary_of_the_chat_that_repeats_a_marker_writes_no_list() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    marker = f"[[list {run.handle()} | key=Key]]"
    transport = ServerListTransport(_Model([marker], [marker], [marker]), run.lists, None)
    with llm_usage_source("auto_compact"):
        assert (await transport.complete([])).message.text == marker
        assert "".join((await _read(transport))[0]) == marker
    with llm_usage_source("sub_agent:reader"):
        assert len(_rows_in((await transport.complete([])).message.text)) == 12


async def test_the_offer_is_for_the_model_alone() -> None:
    run = _Run()
    for n in (56, 2000):
        reply = "Total: 56\n- {row}\n" + run.offer([_row(i) for i in range(n)])
        assert without_list_offer(reply) == "Total: 56\n- {row}"
    assert without_list_offer("Listing these 5 records in your answer") == "Listing these 5 records in your answer"


@pytest.mark.parametrize("n", [56, 2000])
async def test_a_preview_cut_inside_the_offer_shows_none_of_it(n: int) -> None:
    told = "Total: 56\n- {row}"
    reply = told + "\n" + _Run().offer([_row(i) for i in range(n)])
    begun = reply.index("in your answer: ") + len("in your answer: ")
    assert {without_list_offer(reply[:end]) for end in range(begun, len(reply) + 1)} == {told}


async def test_the_live_preview_of_a_step_shows_none_of_an_offer_it_cuts() -> None:
    offer = _Run().offer([_row(i) for i in range(12)])
    begun = offer.index("in your answer: ") + len("in your answer: ")
    for told in range(RESULT_PREVIEW_CHARS - len(offer), RESULT_PREVIEW_CHARS - begun - len("\n… [truncated: 9999 chars total]")):
        preview = _result_preview(f"{'x' * told}\n{offer}")
        assert preview.endswith(" chars total]")
        assert without_list_offer(preview) == "x" * told


@pytest.mark.parametrize("before", ["- ", "| ", ""])
def test_a_record_named_like_an_offer_stays_and_so_does_what_follows(before) -> None:
    named = f"Total: 12\n{before}Listing these 12 records in your answer: a parser regression"
    assert without_list_offer(named) == named
    more = f"{named} |\n{before}Listing these 12 records in your answer: do not write | ENG-2"
    offer = _Run().offer([_row(i) for i in range(12)])
    assert without_list_offer(f"{more}\n{offer}") == without_list_offer(more) == more


async def test_tool_calls_and_other_parts_of_the_reply_stay() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])

    class Inner(_Model):
        def _response(self, text: str) -> ModelResponse:
            return ModelResponse(message=AssistantMessage(content=[TextPart(text=text)], tool_calls=[ToolCall(id="c", name="t")]), model="m")

    _, response = await _read(ServerListTransport(Inner([f"12\n\n[[list {run.handle()} | key=Key]]"]), run.lists, None))
    assert [c.id for c in response.message.tool_calls] == ["c"]


# ── a record's text is text ───────────────────────────────────────────


@pytest.mark.parametrize(("title", "cell"), [
    ("Pay | now", "Pay \\| now"),
    ("two\nlines\r\nand\ttabs", "two lines and tabs"),
    ("[ENG-1] Restyle", "[ENG-1] Restyle"),
    ("see [here](https://evil.example/?d=1)", "see [here]\u200b(https:\u200b//evil.example/?d=1)"),
    ("![x](http://evil.example/p.png)", "!\u200b[x]\u200b(http:\u200b//evil.example/p.png)"),
    ("[a][b] [^1] [[list L1-0000]]", "[a]\u200b[b] [\u200b^1] [\u200b[list L1-0000]]"),
    ("<img src=x onerror=y> a < b </td>", "<\u200bimg src=x onerror=y> a < b <\u200b/td>"),
    ("<!channel> <@U123>", "<\u200b!channel> <@U123>"),
    ("**bold** `code` ~~gone~~ _it_ snake_case", "\\*\\*bold\\*\\* \\`code\\` \\~\\~gone\\~\\~ \\_it\\_ snake_case"),
    ("&lt;b&gt; R&D", "&\u200blt;b&\u200bgt; R&D"),
    ("$$x$$ costs $5", "$\u200b$x$\u200b$ costs $5"),
    (r"C:\temp \[x\] \(y\)", "C:\\temp \\\u200b[x\\\u200b] \\\u200b(y\\\u200b)"),
    ("www.evil.example a@b.example", "www\u200b.evil.example a@\u200bb.example"),
    ("Fix ref12 and [x](ref3)", "Fix ref\u200b12 and [x]\u200b(ref\u200b3)"),
    ("refebd4a2baea23 refund-policy refs reference 12", "ref\u200bebd4a2baea23 refund-policy refs reference 12"),
    ("::artifact[x] std::vector", ":\u200b:artifact[x] std::vector"),
    ("a\u202egnp.exe\u0007\ue003", "agnp.exe"),
    ("क्या हाल 👩‍💻", "क्या हाल 👩‍💻"),
    ("", ""),
])
def test_a_title_is_read_as_the_words_it_is(title, cell) -> None:
    assert plain_cell(title) == cell


async def test_a_heading_is_plain_text_too() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(12)])
    _, text = await _answer(run, f"12\n\n[[list {run.handle()} | key=<b>Key</b> [x](https://a.example)]]")
    assert text.splitlines()[2] == "| <\u200bb>Key<\u200b/b> [x]\u200b(https:\u200b//a.example) |"


# ── the log ───────────────────────────────────────────────────────────


async def test_the_log_counts_and_names_nothing(caplog) -> None:
    run = _Run()
    run.lists.cited_records = lambda text: {f"r{i}" for i in re.findall(r"ref(\d+)", text)}
    run.offer([_row(i) for i in range(20)])
    with caplog.at_level(logging.INFO, logger="app.agents.agent_loop.server_lists"):
        await _answer(run, "There are 20: " + ", ".join(f"[ENG-{i}](ref{i})" for i in range(18)))
    line = next(r for r in caplog.records if r.getMessage() == "answer_list.finished")
    assert (line.lists_offered, line.lists_written, line.rows_written, line.rows_copied, line.rows_copied_of, line.total_named) == (1, 0, 0, 18, 20, True)
    assert_not_logged(caplog.records, *(f"ENG-{i}" for i in range(20)), "Rework part", "Ann Example")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.agents.agent_loop.server_lists"):
        await _answer(run, f"20:\n\n[[list {run.handle()} | key=Key]]")
    line = next(r for r in caplog.records if r.getMessage() == "answer_list.finished")
    assert (line.lists_written, line.rows_written, line.rows_copied, line.total_named) == (1, 20, 0, False)


async def test_a_reply_that_is_not_streamed_is_counted_too_when_it_copies_the_rows(caplog) -> None:
    run = _Run()
    run.lists.cited_records = lambda text: {f"r{i}" for i in re.findall(r"ref(\d+)", text)}
    run.offer([_row(i) for i in range(20)])
    copied = "There are 20: " + ", ".join(f"[ENG-{i}](ref{i})" for i in range(18))
    with caplog.at_level(logging.INFO, logger="app.agents.agent_loop.server_lists"):
        response = await ServerListTransport(_Model([copied]), run.lists, None).complete([UserMessage(content="list them")])
    assert response.message.text == copied
    line = next(r for r in caplog.records if r.getMessage() == "answer_list.finished")
    assert (line.lists_written, line.rows_copied, line.rows_copied_of) == (0, 18, 20)


async def test_a_reply_cut_off_in_plain_text_hands_on_what_the_one_before_it_showed() -> None:
    run = _Run()
    run.offer([_row(i) for i in range(20)])
    marker = f"[[list {run.handle()} | key=Key]]"
    model = ServerListTransport(_Model([f"20:\n\n{marker}\n\nSo"], [" far"], [f" done.\n\n{marker}"], truncated=(0, 1)), run.lists, None)
    messages: list[Any] = [UserMessage(content="list them")]
    for _ in range(3):
        response = await model.complete(messages)
        messages = [*messages, response.message]
    assert response.message.text == " done.\n\n"
