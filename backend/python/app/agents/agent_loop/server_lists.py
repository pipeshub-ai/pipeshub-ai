"""Long lists of records that the server writes into an answer.

A model that copies a long list row by row loses rows, and most of the time such an answer takes is the copying. So
``find_records`` keeps the rows it found in the run (``offer_list``) and tells the model of a marker::

    [[list L1-7f3a | key=Ticket | status=Status]]

The model writes the marker where the list belongs, with the columns and their headings; ``ServerListTransport`` puts
the rows there. It does so in the model's text itself, before anything reads it: the live answer, its numbered copy,
the saved text, the history of the next question and every client get one and the same Markdown table.

What a marker can show is decided here, never by the model: only rows that this run's tool gave this asker, by a handle
with characters no record's text and no earlier answer can know, each row once, and only with its citation, so that the
rules for a cited record (who may see the answer, a record lost or deleted) hold for each. A record's text goes in as
plain text (``plain_cell``).
"""

from __future__ import annotations

import copy
import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from itertools import takewhile
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.messages import AssistantMessage, TextPart
from app.agent_loop_lib.core.responses import ModelResponse, StopReason, TokenUsage
from app.agent_loop_lib.core.streaming import StreamCompleteEvent, TextDeltaEvent
from app.agent_loop_lib.core.usage_source import MAIN_SOURCE, current_llm_usage_source
from app.agent_loop_lib.transport.base import LLMTransport
from app.utils.env_utils import env_bool
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event
from harness_core.models.output_bound import output_limit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence

    from app.agent_loop_lib.core.context import CancellationToken
    from app.agent_loop_lib.core.messages import Message
    from app.agent_loop_lib.core.responses import StructuredResponse
    from app.agent_loop_lib.core.streaming import StreamEvent
    from app.agent_loop_lib.core.tool_schema import ToolChoice, ToolSchema

logger = logging.getLogger(__name__)

SERVER_WRITTEN_LISTS_ENV_VAR = "PIPESHUB_SERVER_WRITTEN_LISTS"
SERVER_LISTS_KEY = "_server_lists"

# Models copy a list of this length without losing a row; a longer one is offered to them.
LONGEST_COPIED_LIST = 10
# The rows one answer holds. The live view is sent the whole answer again with each refresh, and the next question is
# given it as history.
MAX_ROWS_IN_ANSWER = 500
# What a run keeps of its lists: of one, and of all of them.
MAX_ROWS_OF_LIST = 2_000
MAX_ROWS_KEPT = 6_000
_ROWS_PER_PIECE = 50
_LONGEST_MARKER = 1_000

_OFFER_LEAD = (
    "do not write the rows out yourself. Put the next line, alone on a line, where the list belongs; the server shows "
)
LIST_OFFER_MSG = (
    "Listing these {n} records in your answer: " + _OFFER_LEAD + "{shown} there as a table, each with its citation:\n"
    "[[list {handle} | {example}]]\n"
    "Columns you may use: {columns}. After each \"=\" write the column's heading in the language of your answer. You "
    "need no further page for it. Write rows yourself only for a part of these records (the first few, a selection) or "
    "a grouping."
)
_FIRST_ROWS_MSG = (
    " An answer holds {most} rows: say that it lists the first {most} of {n} and that you can go on. To go on when "
    "asked, add | from={next}"
)

_OFFER = re.compile(
    # On a line of its own and in our own words: a record may be named like the first of them.
    # A step's preview is cut at a length and says so (``tool_loop._result_preview``): an offer cut there goes to its end.
    r"(?:\A|\n)Listing these \d+ records in your answer: "
    rf"(?:{re.escape(_OFFER_LEAD)}(?:.*? or a grouping\.(?: An answer holds .*?\| from=\d+| [^\n]*\Z)?|.*)"
    r"|(?P<cut>[^\n…]*)(?:… \[truncated: \d+ chars total\])?\Z)",
    re.DOTALL,
)

_HANDLE = r"L\d{1,3}-[0-9a-f]{4}"
_COLUMN = r"\|(?:[^|\]\n]|\](?!\]))*"
_MARKER = re.compile(rf"\[\[list ({_HANDLE})[ \t]*((?:{_COLUMN})*)\]\]")
# What may still become a marker, in a text that has not ended.
_OPEN_MARKER = re.compile(rf"\[\[list (?:{_HANDLE}[ \t]*(?:{_COLUMN})*\]?|L[0-9a-f-]*)?")
_MARKER_START = "[[list "
_ISSUE_KEY = re.compile(r"\[([A-Za-z][A-Za-z0-9_]*-\d+)\]\s+(?=\S)")

# Fields of a row that tell the model how to read a record, not a reader what it is.
_NOT_COLUMNS = frozenset({"record_id", "indexed", "indexing_status", "attributes"})
# Fields whose stored values are our own names in capitals.
_OUR_NAMES = frozenset({"type", "item_type", "source", "priority", "outcome", "health"})
_NO_VALUE = "–"

_BREAK = "\u200b"
# Characters that turn the reading direction of what follows, also outside the cell.
_DIRECTION = re.compile("[\u202a-\u202e\u2066-\u2069]")
# Marks that would format the text, answered with a backslash.
_FORMATTING = re.compile(r"[*`|~]|(?<![^\W_])_|_(?![^\W_])")
# Pairs that would start a link, a footnote, a marker, HTML, an entity or a formula. An unseen character between the two
# undoes them; a backslash would not, as the page reads ``\[`` and ``\(`` as the start of a formula.
_PAIRS = re.compile(
    r"(\](?=[(\[:])|!(?=\[)|\[(?=[\[^])|<(?=[A-Za-z/!?])|&(?=#?\w+;)|\$(?=\$)|\\(?=[!-/:-@\[-`{-~])"
    # A bare address or a mail address becomes a link by itself, and a Citation ID (``ref12``, ``ref94a892f1ec56``) a citation.
    # ``::artifact`` marks a file card, which only the server writes.
    r"|:(?=:(?:artifact|download_conversation_task)\b)|\b(?:https?|ftp):(?=//)|\bwww(?=\.)|(?<=\w)@(?=[\w-]+\.)|\bref(?=[0-9a-f]*\d))",
    re.IGNORECASE,
)


def plain_cell(text: object) -> str:
    """``text`` for a table cell, read as the words it is: no mark-up, no link, no second line."""
    kept = (c for c in _DIRECTION.sub("", str(text)) if c.isspace() or unicodedata.category(c) not in ("Cc", "Co", "Cs"))
    words = " ".join("".join(kept).split())
    return _FORMATTING.sub(lambda m: "\\" + m[0], _PAIRS.sub(lambda m: m[1] + _BREAK, words))


def without_list_offer(text: str) -> str:
    """A tool's reply for anybody but this run's model: a reader of its steps, or a later request, whose lists have other
    handles."""
    if "Listing these " not in text:
        return text
    return _OFFER.sub(lambda m: "" if m["cut"] is None or _OFFER_LEAD.startswith(m["cut"]) else m[0], text)


def _name(value: str) -> str:
    """Our own name for a value as words: ``SUB_ISSUE`` is "Sub issue"."""
    return _NO_VALUE if value == "UNKNOWN" else value.replace("_", " ").capitalize() if value.isupper() else value


def _issue_key(view: Mapping[str, Any]) -> re.Match[str] | None:
    return _ISSUE_KEY.match(str(view.get("title") or ""))


def columns_of(views: Sequence[Mapping[str, Any]]) -> list[str]:
    """The columns these rows can fill: ``key`` where titles start with an issue key, then every field one of them holds."""
    found = dict.fromkeys(["key"] if any(_issue_key(v) for v in views) else [])
    for view in views:
        for name, value in view.items():
            if name not in _NOT_COLUMNS:
                found.update(dict.fromkeys(value if name == "people" else [name]))
    return list(found)


def _cell(view: Mapping[str, Any], column: str, *, with_key: bool) -> str:
    key = _issue_key(view)
    if column == "key":
        return plain_cell(key[1]) if key else _NO_VALUE
    if column == "title":
        title = str(view.get("title") or "")
        return plain_cell(title[key.end():] if key and with_key else title) or _NO_VALUE
    value = view.get(column) if column in view else (view.get("people") or {}).get(column)
    if column == "state_category" and value:
        value = str(value).split(" (", 1)[0].replace("_", " ").capitalize()
    values = value if isinstance(value, (list, tuple, set)) else [value]
    words = [_name(str(v)) if column in _OUR_NAMES else str(v) for v in values if v not in (None, "")]
    return plain_cell(", ".join(words)) or _NO_VALUE


@dataclass
class KeptList:
    """The rows of one ``find_records`` call, in its order."""

    handle: str
    total: int
    rows: list[Any]
    record_ids: list[str]
    view: Callable[[Any], dict[str, Any]]
    # Cites the rows given and notes them as read; their Citation IDs by record id. A row it leaves out is not written.
    cite: Callable[[list[dict[str, Any]]], Awaitable[Mapping[str, str]]]
    columns: list[str]


@dataclass
class Written:
    """What one reply shows of the run's lists: the rows by handle. A reply that is taken back (its stream broke, or a tool
    call follows it) takes this with it, so the next one writes its lists anew."""

    rows: dict[str, set[int]] = field(default_factory=dict)
    count: int = 0


class ServerLists:
    """The lists of one run. ``cited_records``: the records a text cites, by the run's Citation IDs."""

    def __init__(self, cited_records: Callable[[str], set[str]] = lambda _: set()) -> None:
        self.token = secrets.token_hex(2)
        self.kept: dict[str, KeptList] = {}
        # Of each reply cut off at the output limit, by its text and those of the cut off ones it goes on from, for the one
        # that goes on from it. Agents of one run reply side by side, so the last one is not always the one that goes on, and
        # its text alone does not tell whose it is: one cut off before its first word has none.
        self.cut_off: dict[tuple[str, ...], Written] = {}
        self.cited_records = cited_records

    def next_handle(self) -> str:
        return f"L{len(self.kept) + 1}-{self.token}"

    def has_room(self, rows: int) -> bool:
        return sum(len(k.rows) for k in self.kept.values()) + rows <= MAX_ROWS_KEPT


def server_lists_in(state: Mapping[str, Any] | None) -> ServerLists | None:
    found = (state or {}).get(SERVER_LISTS_KEY)
    return found if isinstance(found, ServerLists) else None


def offer_list(
    state: Mapping[str, Any], *, rows: list[Any], record_ids: list[str], total: int,
    view: Callable[[Any], dict[str, Any]], cite: Callable[[list[dict[str, Any]]], Awaitable[Mapping[str, str]]],
) -> str:
    """Keeps ``rows`` (the first of ``total``, in the order shown) for the answer, and returns the line that tells the model
    how to list them. Empty where the model lists them itself: a short list, or a run whose answer the server does not
    write into."""
    lists = server_lists_in(state)
    rows, record_ids = rows[:MAX_ROWS_OF_LIST], record_ids[:MAX_ROWS_OF_LIST]
    if lists is None or min(total, len(rows)) <= LONGEST_COPIED_LIST or not lists.has_room(len(rows)):
        return ""
    columns = columns_of([view(row) for row in rows])
    kept = KeptList(lists.next_handle(), total, rows, record_ids, view, cite, columns)
    lists.kept[kept.handle] = kept
    example = " | ".join(f"{name}={heading}" for name, heading in _usual_columns(columns))
    whole = total <= MAX_ROWS_IN_ANSWER
    offer = LIST_OFFER_MSG.format(
        n=total, shown=f"all {total} rows" if whole else f"the first {MAX_ROWS_IN_ANSWER} rows", handle=kept.handle,
        example=example, columns=", ".join(columns),
    )
    return offer if whole else offer + _FIRST_ROWS_MSG.format(most=MAX_ROWS_IN_ANSWER, n=total, next=MAX_ROWS_IN_ANSWER + 1)


def _usual_columns(columns: Sequence[str]) -> list[tuple[str, str]]:
    return [(name, name.capitalize()) for name in ("title", "status") if name in columns] or [(columns[0], columns[0].capitalize())]


@dataclass
class _Asked:
    """What a marker asks for."""

    kept: KeptList
    columns: list[tuple[str, str]]
    first: int


def _read_marker(lists: ServerLists, handle: str, rest: str) -> _Asked | None:
    kept = lists.kept.get(handle)
    if kept is None:
        return None
    columns: dict[str, str] = {}
    first = 1
    for part in rest.split("|"):
        name, _, heading = (bit.strip() for bit in part.partition("="))
        name = name.lower()
        if name == "from":
            first = int(heading) if heading.isdecimal() and 0 < int(heading) else 1
        elif name in kept.columns:
            columns[name] = plain_cell(heading) or name.capitalize()
    return _Asked(kept, list(columns.items()) or _usual_columns(kept.columns), first)


def _numbers_in(text: str) -> set[int]:
    """The numbers the model names, in any script; not those of a table."""
    words = "\n".join(line for line in text.splitlines() if not line.startswith("|"))
    return {int(n) for found in re.findall(r"\d[\d.,\u00a0\u202f]*", words) if (n := re.sub(r"\D", "", found)).isdecimal()}


class _AnswerText:
    """One reply's text on its way to its readers: markers replaced, everything else as it came."""

    def __init__(self, lists: ServerLists, before: tuple[str, ...], cancelled: Callable[[], bool]) -> None:
        self._lists = lists
        self._cancelled = cancelled
        self.before = before  # what the reply goes on from, when the ones before were cut off
        # A copy: a reply that is taken back leaves the one it goes on from as it was.
        self.written = copy.deepcopy(lists.cut_off.get(before)) or Written()
        self._held = ""
        self.sent = ""
        self.changed = False
        self._breaks_due = 0

    async def add(self, delta: str) -> AsyncIterator[str]:
        self._held += delta
        async for piece in self._pieces():
            yield piece

    async def end(self, *, cut_off: bool) -> AsyncIterator[str]:
        """The rest. A marker cut off with the reply goes, as the model writes it again; one it forgot to close counts."""
        held, self._held = self._held, ""
        if cut_off and held.startswith(_MARKER_START) and _OPEN_MARKER.fullmatch(held):
            self.changed = True
            return
        asked = self._asked(_MARKER.fullmatch(held.rstrip("] \t") + "]]"))
        if asked is not None:
            self.changed = True
            async for piece in self._table(asked):
                yield piece
        elif held:
            yield self._pass_on(held)

    def _asked(self, found: re.Match[str] | None) -> _Asked | None:
        return _read_marker(self._lists, found[1], found[2]) if found is not None else None

    async def _pieces(self) -> AsyncIterator[str]:
        text, at = self._held, 0
        while (at := text.find("[", at)) >= 0:
            found = _MARKER.match(text, at)
            asked = self._asked(found)
            if found is not None and asked is not None:
                self.changed = True
                if at:
                    yield self._pass_on(text[:at])
                async for piece in self._table(asked):
                    yield piece
                text, at = text[found.end():], 0
            elif len(text) - at < _LONGEST_MARKER and (
                _MARKER_START.startswith(text[at:]) or _OPEN_MARKER.fullmatch(text, at)
            ):
                break  # may still become a marker
            else:
                at += 1
        at = len(text) if at < 0 else at
        self._held = text[at:]
        if at:
            yield self._pass_on(text[:at])

    def _pass_on(self, text: str) -> str:
        if self._breaks_due:
            # A table ends with a blank line, whatever the model writes behind the marker.
            bare = text.lstrip("\n")
            given = len(text) - len(bare)
            if bare:
                text = "\n" * max(0, self._breaks_due - given) + text
                self._breaks_due = 0
            else:
                self._breaks_due = max(0, self._breaks_due - given)
        self.sent += text
        return text

    async def _table(self, asked: _Asked) -> AsyncIterator[str]:
        kept = asked.kept
        shown = self.written.rows.setdefault(kept.handle, set())
        room = MAX_ROWS_IN_ANSWER - self.written.count
        wanted = [i for i in range(asked.first - 1, len(kept.rows)) if i not in shown][:max(room, 0)]
        said = "".join(self.before) + self.sent
        if not wanted and shown:
            return  # the list stands in the answer already
        again = bool(shown)
        ends = len(said) - len(said.rstrip("\n")) if said.strip() else 2
        due, self._breaks_due = self._breaks_due, max(0, 2 - ends)
        head = "| " + " | ".join(heading for _, heading in asked.columns) + " |\n|" + "---|" * len(asked.columns)
        written = 0
        names = [name for name, _ in asked.columns]
        # The citation stands behind what names the record.
        cited = next((names.index(name) for name in ("key", "title") if name in names), 0)
        for at in range(0, len(wanted), _ROWS_PER_PIECE):
            if self._cancelled():
                return
            views = [kept.view(kept.rows[i]) for i in wanted[at:at + _ROWS_PER_PIECE]]
            refs = await self._cited(kept, views)
            lines = []
            for i, view in zip(wanted[at:at + _ROWS_PER_PIECE], views, strict=True):
                ref = refs.get(str(view.get("record_id")))
                if ref is None:
                    continue
                cells = [_cell(view, name, with_key="key" in names) for name in names]
                cells[cited] += f" [source]({ref})"
                lines.append(f"\n| {' | '.join(cells)} |")
                shown.add(i)
            if lines:
                yield self._pass_on(("" if written else head) + "".join(lines))
            written += len(lines)
            self.written.count += len(lines)
        if again and wanted and not written:
            self._breaks_due = due
            return  # what the answer does not show yet cannot be cited now either
        # The count under the list, in figures as the server does not know the answer's language: where the list is not
        # whole, and where the answer names a number and it is another one.
        numbers = _numbers_in(said)
        count = ""
        if written < len(wanted) or not wanted:
            count = f"{written} / {kept.total}"
        elif written < kept.total:
            count = f"{wanted[0] + 1}–{wanted[-1] + 1} / {kept.total}"
        elif numbers and kept.total not in numbers:
            count = f"{written} / {kept.total}"
        if count:
            self._breaks_due = 2 if written else self._breaks_due
            yield self._pass_on(count)
        self._breaks_due = 2

    @staticmethod
    async def _cited(kept: KeptList, views: list[dict[str, Any]]) -> Mapping[str, str]:
        try:
            return await kept.cite(views)
        except Exception as exc:
            log_failure(logger, "answer_list.not_cited", exc, include_error_text=False, rows=len(views))
            return {}


def _texts_before(messages: Sequence[Message]) -> tuple[str, ...]:
    """The replies this call goes on from, the first one first: each was cut off at the output limit."""
    replies = (m for m in reversed(messages) if isinstance(m, AssistantMessage))
    return tuple(m.text for m in takewhile(lambda m: m.truncated and not m.tool_calls, replies))[::-1]


def _with_text(message: AssistantMessage, text: str) -> AssistantMessage:
    others = [part for part in message.content if not isinstance(part, TextPart)]
    return message.model_copy(update={"content": [*others, *([TextPart(text=text)] if text else [])]})


class ServerListTransport(LLMTransport):
    """Decorates any ``LLMTransport``: the markers in a reply of the run's agents become the lists they name. Outside every
    other layer, so that the rows are neither counted as the model's output nor cut by its limit."""

    def __init__(self, inner: LLMTransport, lists: ServerLists, token: CancellationToken | None) -> None:
        self._inner = inner
        self._lists = lists
        self._token = token

    @property
    def provider(self) -> str:
        return self._inner.provider

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def accepts_output_limit(self) -> bool:
        return self._inner.accepts_output_limit

    def _cancelled(self) -> bool:
        return self._token is not None and self._token.is_cancelled

    def _writes(self) -> bool:
        """Whether this call may write a list: a summary of the chat or a plan that repeats a marker keeps it as it is."""
        source = current_llm_usage_source()
        return bool(self._lists.kept) and (source == MAIN_SOURCE or source.startswith("sub_agent:"))

    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: list[str] | None = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> ModelResponse:
        response = await self._inner.complete(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )
        if not self._writes():
            return response
        text = _AnswerText(self._lists, _texts_before(messages), self._cancelled)
        async for _ in text.add(response.message.text):
            pass
        async for _ in text.end(cut_off=response.message.truncated):
            pass
        self._ended(text, response.message)
        return response.model_copy(update={"message": _with_text(response.message, text.sent)}) if text.changed else response

    async def complete_structured(
        self,
        messages: list[Message],
        output_schema: dict[str, Any],
        system: str | None = None,
        model: str | None = None,
        max_output_tokens: int | None = None,
    ) -> StructuredResponse:
        return await self._inner.complete_structured(
            messages, output_schema, system, model, **output_limit(max_output_tokens),
        )

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        thinking_budget: int | None = None,
        effort: str | None = None,
        system_blocks: list[str] | None = None,
        max_output_tokens: int | None = None,
        *,
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[StreamEvent]:
        events = self._inner.stream(
            messages, tools, system, model, thinking_budget, effort, system_blocks,
            **output_limit(max_output_tokens),
            **({"tool_choice": tool_choice} if tool_choice else {}),
        )
        if not self._writes():
            async for event in events:
                yield event
            return
        text = _AnswerText(self._lists, _texts_before(messages), self._cancelled)
        async for event in events:
            if isinstance(event, TextDeltaEvent):
                async for piece in text.add(event.delta):
                    if piece:
                        yield TextDeltaEvent(delta=piece)
                if self._cancelled() and text.changed:
                    yield StreamCompleteEvent(response=self._stopped(text.sent, model))
                    return
            elif isinstance(event, StreamCompleteEvent):
                message = event.response.message
                async for piece in text.end(cut_off=message.truncated):
                    if piece:
                        yield TextDeltaEvent(delta=piece)
                if self._cancelled() and text.changed:
                    yield StreamCompleteEvent(response=self._stopped(text.sent, model))
                    return
                self._ended(text, message)
                yield event if not text.changed else StreamCompleteEvent(
                    response=event.response.model_copy(update={"message": _with_text(message, text.sent)}),
                )
            else:
                yield event

    def _stopped(self, text: str, model: str | None) -> ModelResponse:
        return ModelResponse(
            message=AssistantMessage(content=[TextPart(text=text)] if text else []), usage=TokenUsage(),
            stop_reason=StopReason.CANCELLED, model=model or self._inner.model_name,
        )

    def _ended(self, text: _AnswerText, message: AssistantMessage) -> None:
        if message.truncated:
            self._lists.cut_off[*text.before, text.sent if text.changed else message.text] = text.written
        elif not message.tool_calls and text.sent.strip():
            self._log(text)

    def _log(self, text: _AnswerText) -> None:
        """One line per finished answer that a list was offered to, in counts only: how often the model leaves the rows to
        the server, and, of the list it copied most of by itself, how many rows it wrote of how many, and whether it named
        that number. Nothing is added to such an answer: most that leave rows out do so on purpose."""
        lists = list(self._lists.kept.values())
        shown = {handle for handle, rows in text.written.rows.items() if rows}
        cited = self._lists.cited_records(text.sent)
        copied, of = max(((len(cited.intersection(k.record_ids)), k.total) for k in lists if k.handle not in shown), default=(0, 0))
        log_event(
            logger, "answer_list.finished", lists_offered=len(lists), lists_written=len(shown),
            rows_written=text.written.count, rows_copied=copied, rows_copied_of=of,
            total_named=bool(copied) and of in _numbers_in(text.sent),
        )


def with_server_lists(
    factory: Callable[[], LLMTransport], lists: ServerLists | None, token: CancellationToken | None,
) -> Callable[[], LLMTransport]:
    """``factory``'s transport with the run's lists written into its replies; ``factory`` itself for a run without them."""
    if lists is None:
        return factory
    return lambda: ServerListTransport(factory(), lists, token)


def open_server_lists(state: dict[str, Any]) -> ServerLists | None:
    """The lists of a run whose answer this server writes, kept in its tool state; None while the switch is off."""
    if not env_bool(SERVER_WRITTEN_LISTS_ENV_VAR, False):
        return None

    def cited_records(text: str) -> set[str]:
        from app.utils.citations import cited_record_ids

        mapper = state.get("citation_ref_mapper")
        return cited_record_ids(text, mapper.ref_to_url if mapper is not None else None)

    lists = state[SERVER_LISTS_KEY] = ServerLists(cited_records)
    return lists


__all__ = [
    "LIST_OFFER_MSG",
    "MAX_ROWS_IN_ANSWER",
    "MAX_ROWS_OF_LIST",
    "SERVER_LISTS_KEY",
    "SERVER_WRITTEN_LISTS_ENV_VAR",
    "ServerListTransport",
    "ServerLists",
    "columns_of",
    "offer_list",
    "open_server_lists",
    "plain_cell",
    "server_lists_in",
    "with_server_lists",
    "without_list_offer",
]
