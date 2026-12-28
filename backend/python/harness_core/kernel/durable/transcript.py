"""Blob encodings for journal refs and the transcript the kernel sends to the model.

The transcript is rendered from the folded journal, never from worker memory:
assistant turns come from ``rawRef`` (provider-native) when the current model
can use it, else from the normalized ``messageRef``; tool results are placed
in ``model.response.toolCalls`` order, whatever order they were journaled in.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from pydantic import JsonValue, TypeAdapter

from harness_core.context.notes import (
    REPLACED_NOTE,
    UNAVAILABLE_NOTE_ITEM,
    note_message,
    note_reference,
    resolved_items,
    resolved_note_message,
)
from harness_core.context.quoted_selection import split_quoted_selection
from harness_core.context.thread_text import typed_question
from harness_core.context.types import Attribution, HistoryItem
from harness_core.contracts import canonical_json, validate_contract
from harness_core.contracts.generated.labels import Labels
from harness_core.effects.results import decode_result, encode_result
from harness_core.kernel.core.messages import (
    AssistantMessage,
    Message,
    Part,
    TextPart,
    ToolCall,
    ToolMessage,
    ToolMessageMeta,
    UserMessage,
)
from harness_core.kernel.core.tool_content import tool_message_content
from harness_core.kernel.durable.audience import (
    FOREIGN_TURN_STUB,
    HistoryAudience,
    project_turns,
)
from harness_core.log_lines import failure_reason

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from harness_core.contracts.generated.common import ContentRef
    from harness_core.journal.ports import ContentStorePort
    from harness_core.kernel.durable.ports import (
        DurableModelPort,
        ImportedHistory,
        NoteResolver,
    )
    from harness_core.kernel.fold import (
        CompactionRecord,
        ResponseRecord,
        ResultRecord,
        SessionEntry,
        SessionState,
    )
    from harness_core.logs import HarnessLog


def encode_assistant(message: AssistantMessage) -> bytes:
    """Provider-neutral form of a response: text and tool calls only."""
    calls: list[JsonValue] = [
        {"id": c.id, "name": c.name, "args": cast("JsonValue", c.arguments)}
        for c in message.tool_calls or []
    ]
    doc: dict[str, JsonValue] = {"text": message.text, "toolCalls": calls}
    if message.truncated:
        doc["truncated"] = True
    if message.cut is not None:
        doc["cut"] = message.cut
    return canonical_json(doc)


def decode_assistant(data: bytes) -> AssistantMessage:
    doc: dict[str, Any] = json.loads(data)
    calls = [
        ToolCall(id=c["id"], name=c["name"], arguments=c["args"])
        for c in doc["toolCalls"]
    ]
    return AssistantMessage(
        content=doc["text"],
        tool_calls=calls or None,
        truncated=bool(doc.get("truncated")),
        cut=doc.get("cut"),
    )


_PARTS: TypeAdapter[list[Part]] = TypeAdapter(list[Part])


def decode_result_parts(data: bytes) -> list[Part] | None:
    """A multipart result's parts (images included), or ``None`` for any other result."""
    doc = json.loads(data)
    if not doc.get("parts"):
        return None
    return _PARTS.validate_python(doc["content"])


def encode_user_parts(parts: Sequence[Part]) -> bytes:
    """A user message's parts (text and images), e.g. a steering message with attachments."""
    return canonical_json({"parts": cast("JsonValue", _PARTS.dump_python(list(parts), mode="json"))})


def decode_user_parts(data: bytes) -> list[Part]:
    return _PARTS.validate_python(json.loads(data)["parts"])


def decode_result_meta(data: bytes) -> dict[str, JsonValue] | None:
    meta = json.loads(data).get("meta")
    return cast("dict[str, JsonValue]", meta) if isinstance(meta, dict) else None


def result_text(content: JsonValue) -> str:
    return (
        content if isinstance(content, str) else canonical_json(content).decode("utf-8")
    )


class PlainImportedHistory:
    """``ImportedHistory`` without a product's rendering: each entry's text as a
    user or assistant message (``role`` ``user_query`` / ``bot_response``)."""

    async def messages(self, transcript: bytes) -> list[Message]:
        messages: list[Message] = []
        for turn in json.loads(transcript):
            content = str(turn.get("content") or "").strip()
            if not content:
                continue
            if turn.get("role") == "user_query":
                messages.append(UserMessage(content=content))
            elif turn.get("role") == "bot_response":
                messages.append(AssistantMessage(content=[TextPart(text=content)]))
        return messages


class NoNoteResolver:
    """``NoteResolver`` of a host that gives no resolved notes: every reference renders as the missing marker."""

    async def resolve(self, refs: Sequence[str]) -> Mapping[str, str]:
        return {}


class TranscriptRenderer:
    def __init__(
        self,
        content: ContentStorePort,
        model: DurableModelPort,
        history: ImportedHistory | None = None,
        audience: HistoryAudience | None = None,
        run_id: str | None = None,
        *,
        answers_only: bool = False,
        pinned: Sequence[Mapping[str, object]] | None = None,
        notes: NoteResolver | None = None,
        log: HarnessLog | None = None,
    ) -> None:
        self._content = content
        self.log = log
        # Asked again whenever the journal moved, so an item withdrawn since the last request leaves the next one;
        # the renderings of one request (its reduction check and its compile) share one answer.
        self.notes: NoteResolver = notes or NoNoteResolver()
        # (journal seq, references, answer); a ``None`` answer: the resolver failed for that request.
        self._note_texts: tuple[int, frozenset[str], Mapping[str, str] | None] | None = None
        self._model = model
        self._history: ImportedHistory = history or PlainImportedHistory()
        # Set in a shared session (SS2): other participants' turns render as a stub.
        self._audience = audience
        self._run_id = run_id
        # The host pinned that others read the conversation: every earlier run renders as the person's messages and
        # its final answer's text (``_answered``), never its tool calls or results; ``journal_context`` drops the
        # compactions earlier runs wrote, whose summaries were made from those results.
        self.answers_only = answers_only
        # The host pinned the earlier turns this run's model is given (``x.pipeshub.history`` ``pinned``): exactly
        # those, then the run's own entries, and nothing else of the session's journal (no imported history, no other
        # run, no compaction an earlier run wrote: ``journal_context``). ``None``: the journal as it is.
        self.pinned: tuple[dict[str, object], ...] | None = (
            tuple(dict(turn) for turn in pinned) if pinned is not None else None
        )
        self._pinned_messages: list[Message] | None = None
        self._cache: dict[str, bytes] = {}
        # One rendering per transcript and attempt, as legacy seeds a request once.
        self._imported: dict[str, list[Message]] = {}

    @property
    def run_id(self) -> str | None:
        """The run this transcript is rendered for, when the caller names none."""
        return self._run_id

    async def blob(self, ref: ContentRef) -> bytes:
        cached = self._cache.get(ref.ref)
        if cached is None:
            cached = await self._content.get(ref)
            self._cache[ref.ref] = cached
        return cached

    async def assistant(
        self,
        message_ref: ContentRef,
        raw_ref: ContentRef | None,
        *,
        provider: str,
        transport: str,
    ) -> AssistantMessage:
        if raw_ref is not None:
            restored = self._model.restore(
                await self.blob(raw_ref), provider=provider, transport=transport
            )
            if restored is not None:
                return restored
        return decode_assistant(await self.blob(message_ref))

    async def imported(self, ref: ContentRef) -> list[Message]:
        rendered = self._imported.get(ref.ref)
        if rendered is None:
            transcript = await self.blob(ref)
            if self._audience is not None:
                transcript = canonical_json(
                    cast(
                        "JsonValue",
                        project_turns(
                            (t for t in json.loads(transcript) if isinstance(t, dict)),
                            self._audience,
                        ),
                    )
                )
            rendered = await self._history.messages(transcript)
            self._imported[ref.ref] = rendered
        return [m.model_copy(deep=True) for m in rendered]

    async def owns_summary(self, session: SessionState, summary: CompactionRecord, run_id: str | None) -> bool:
        """Whether the actor's own run wrote ``summary`` and every turn it covers is theirs; always with no audience.
        One that can't be told is not theirs."""
        audience, own = self._audience, run_id or self._run_id
        if audience is None:
            return True
        if not audience.owns_run(summary.run_id, own):
            return False
        for entry in session.entries:
            if not summary.range.from_seq <= entry.seq <= summary.range.to_seq:
                continue
            if entry.role == "imported":
                turns = json.loads(await self.blob(entry.text_ref)) if entry.text_ref is not None else []
                if not all(audience.owns_turn(turn) for turn in turns if isinstance(turn, dict)):
                    return False
            elif not audience.owns_run(entry.run_id, own) and entry.run_id not in session.command_runs:
                return False
        return True

    async def prime(self, session: SessionState) -> None:
        """Renders the session's imported histories now, for the side effects a
        product's rendering has (the citation refs of their attachments).

        A run whose host pinned its earlier turns primes those instead: its model is
        given only them, so a resume seeds no ref from a row the asker may not see,
        and its refs come in the same order as on its first attempt."""
        if self.pinned is not None:
            _ = await self.pinned_history()
            return
        for entry in session.entries:
            if entry.role == "imported" and entry.text_ref is not None:
                _ = await self.imported(entry.text_ref)

    async def render(self, session: SessionState) -> list[Message]:
        """The session's transcript as a record (a run's final transcript): its notes as their references only."""
        messages, _ = await self.render_for(session, None, resolve=False)
        return messages

    async def render_for(
        self, session: SessionState, run_id: str | None, *, resolve: bool = True
    ) -> tuple[list[Message], int | None]:
        """The session's transcript, and where ``run_id``'s own input message is in it."""
        messages: list[Message] = []
        input_index: int | None = None
        for item in await self.render_items(session, run_id, resolve=resolve):
            if item.own_input:
                input_index = len(messages)
            messages.extend(item.messages)
        return messages, input_index

    async def pinned_history(self) -> list[Message]:
        """The host's pinned earlier turns as the model is given them, rendered once per transcript and attempt."""
        if self.pinned is None:
            return []
        if self._pinned_messages is None:
            self._pinned_messages = await self._history.messages(canonical_json(list(self.pinned)))
        return [m.model_copy(deep=True) for m in self._pinned_messages]

    async def render_items(
        self, session: SessionState, run_id: str | None, *, resolve: bool = True
    ) -> list[HistoryItem]:
        """The transcript as history items (P4): an entry with its tool results, an imported
        history, or one item per foreign run (SS2's stub, or a passed turn carrying the
        provenance the context compiler quotes it with). ``resolve`` off: resolved notes as their references."""
        if self.pinned is not None:
            items = await self._pinned_items(session, run_id or self._run_id)
        else:
            items = await self._journal_items(session, run_id)
        return await self._resolved(session, items, resolve=resolve)

    async def _journal_items(self, session: SessionState, run_id: str | None) -> list[HistoryItem]:
        items: list[HistoryItem] = []
        stubbed_run: str | None = None
        passed = _EarlierRun()
        earlier = _EarlierRun()
        own = run_id or self._run_id
        for entry in session.entries:
            if passed.run_id is not None and entry.run_id != passed.run_id:
                items.append(await self._passed(passed))
                passed = _EarlierRun()
            if earlier.run_id is not None and entry.run_id != earlier.run_id:
                items.append(await self._answered(earlier))
                earlier = _EarlierRun()
            # A person's /run and its output reach a model only when the person attaches them (SLASH3 SD9).
            if entry.run_id is not None and entry.run_id != own and entry.run_id in session.command_runs:
                continue
            if entry.role == "imported":
                if entry.text_ref is not None:
                    items.append(_item(entry, tuple(await self.imported(entry.text_ref))))
                stubbed_run = None
                continue
            if self._audience is not None and not self._audience.owns_run(
                entry.run_id, run_id or self._run_id
            ):
                if self._audience.passed_run(entry.run_id):
                    passed.take(entry)
                    stubbed_run = None
                    continue
                # Nothing of another participant's turn is read: one stub for the run.
                if entry.run_id != stubbed_run:
                    items.append(_item(entry, tuple(_stub_messages())))
                    stubbed_run = entry.run_id
                else:
                    items[-1] = replace(items[-1], last_seq=_last_seq(entry))
                continue
            stubbed_run = None
            if self.answers_only and entry.run_id is not None and entry.run_id != own:
                earlier.take(entry)
                continue
            if entry.role == "note" and entry.note is not None:
                items.append(replace(_item(entry, ()), note=(entry.note.key, entry.note.hash)))
                continue
            if entry.role == "user":
                user = await self._user(entry, run_id)
                if user is not None:
                    items.append(user)
                continue
            if entry.response is not None:
                items.append(await self._response(entry, entry.response))
        if passed.run_id is not None:
            items.append(await self._passed(passed))
        if earlier.run_id is not None:
            items.append(await self._answered(earlier))
        return items

    async def _pinned_items(self, session: SessionState, own: str | None) -> list[HistoryItem]:
        """A run whose host pinned its earlier turns: those turns as one item before everything the journal holds,
        then this run's own entries as they were; no imported history and no other run's entry is read."""
        items: list[HistoryItem] = []
        pinned = await self.pinned_history()
        if pinned:
            items.append(HistoryItem(first_seq=0, last_seq=0, messages=tuple(pinned)))
        for entry in session.entries:
            if own is None or entry.run_id != own or entry.role == "imported":
                continue
            if entry.role == "note" and entry.note is not None:
                items.append(replace(_item(entry, ()), note=(entry.note.key, entry.note.hash)))
                continue
            if entry.role == "user":
                user = await self._user(entry, own)
                if user is not None:
                    items.append(user)
                continue
            if entry.response is not None:
                items.append(await self._response(entry, entry.response))
        return items

    async def resolve_notes(self, notes: Sequence[tuple[str, ...]], *, at_seq: int | None = None) -> list[list[str]]:
        """Each note's item texts from its references, with one call to the resolver. With ``at_seq`` the answer is
        the request's: while the journal is still at ``at_seq``, references it covered are read from it, so every
        note of one request reads an item the same way (a failure too); the next request asks again."""
        refs = tuple(dict.fromkeys(ref for note in notes for ref in note))
        cached = self._note_texts
        texts: Mapping[str, str] | None
        if not refs:
            texts = {}
        elif at_seq is not None and cached is not None and cached[0] == at_seq and cached[1].issuperset(refs):
            texts = cached[2]
        else:
            try:
                texts = await self.notes.resolve(list(refs))
            except Exception as exc:
                # An outage is not an absence: the items read "unavailable", never "withdrawn", and the run goes on.
                # Only the failure's class is logged: a resolver's message may quote what it was reading.
                if self.log is not None:
                    self.log.warning("context.notes_unavailable", reason=failure_reason(exc), refs=len(refs))
                texts = None
            if at_seq is not None:
                self._note_texts = (at_seq, frozenset(refs), texts)
        if texts is None:
            return [[UNAVAILABLE_NOTE_ITEM] * len(note) for note in notes]
        return [resolved_items(note, texts) for note in notes]

    async def _resolved(self, session: SessionState, items: list[HistoryItem], *, resolve: bool) -> list[HistoryItem]:
        """The notes' items (rendered empty) with their text, resolved in one call. The latest note of a key among
        those this run shows is the one shown; an earlier one renders as replaced, so the model never reads two
        versions of a note. A note this run does not render (another participant's) is never resolved."""
        placed = [i for i, item in enumerate(items) if item.note is not None and not item.messages]
        if not placed:
            return items
        notes = {e.seq: e.note for e in session.entries if e.note is not None}
        latest: dict[str, int] = {}
        for i in placed:
            seq = items[i].first_seq
            latest[notes[seq].key] = max(latest.get(notes[seq].key, seq), seq)
        shown = [i for i in placed if latest[notes[items[i].first_seq].key] == items[i].first_seq]
        refs = [tuple(notes[items[i].first_seq].refs) for i in shown]
        texts = (
            [note_message(t) for t in await self.resolve_notes(refs, at_seq=session.seq)]
            if resolve
            else [note_message([note_reference(r)]) for r in refs]
        )
        out = list(items)
        for i in placed:
            out[i] = replaced_note(items[i])
        for i, note_refs, text in zip(shown, refs, texts, strict=True):
            out[i] = replace(items[i], messages=(resolved_note_message(note_refs, text),))
        return out

    async def _user(self, entry: SessionEntry, run_id: str | None) -> HistoryItem | None:
        if entry.content_ref is not None:
            parts = decode_user_parts(await self.blob(entry.content_ref))
            return _item(entry, (UserMessage(content=parts),))
        if entry.text_ref is None:
            return None
        mine = run_id is not None and entry.run_id == run_id and not entry.injected
        own = mine and entry.input_seq is None
        text = (await self.blob(entry.text_ref)).decode("utf-8")
        # What a Slack thread said beside an earlier turn's question was for that turn alone.
        message = UserMessage(content=text if mine or entry.injected else typed_question(text), injected=entry.injected)
        # A steering message (``input_seq``) is the user's too: a compaction keeps it verbatim.
        return _item(entry, (message,), own_input=own, user_input=mine)

    async def _response(self, entry: SessionEntry, response: ResponseRecord) -> HistoryItem:
        messages: list[Message] = [
            await self.assistant(
                response.message_ref,
                response.raw_ref,
                provider=response.provider,
                transport=response.transport,
            )
        ]
        labels: dict[str, Labels] = {}
        invocations: dict[str, str] = {}
        for call in response.tool_calls:
            result = entry.results.get(call.call_id)
            if result is None:
                # Only a run stopped outside a worker (Node cancelling a
                # suspended run) leaves one; a provider rejects an unpaired call.
                messages.append(ToolMessage(content="cancelled", tool_call_id=call.call_id, is_error=True))
                continue
            invocations[call.call_id] = result.invocation_id
            if result.labels is not None:
                labels[call.call_id] = validate_contract(Labels, result.labels)
            messages.append(await self._result(call.call_id, result))
        return _item(entry, tuple(messages), result_labels=labels, invocations=invocations)

    async def _result(self, call_id: str, result: ResultRecord) -> ToolMessage:
        meta: dict[str, JsonValue] | None = None
        parts: list[Part] | None = None
        content: JsonValue = result.status
        is_error = result.status != "ok"
        if result.result_ref is not None:
            raw = await self.blob(result.result_ref)
            content, is_error = decode_result(raw)
            meta = decode_result_meta(raw)
            parts = decode_result_parts(raw)
        return ToolMessage(
            content=parts if parts is not None else tool_message_content(content),
            tool_call_id=call_id,
            is_error=is_error or result.status != "ok",
            artifact_meta=ToolMessageMeta.model_validate(meta) if meta else None,
        )

    async def _answered(self, run: _EarlierRun) -> HistoryItem:
        """An earlier run in a conversation others read (``answers_only``): what the person wrote into it and what it
        replied to each (``_told``), one item, nothing it read or called. A fact the current run states that no earlier
        answer said must then come from its own tools, which cite it."""
        messages: list[Message] = []
        for told in await self._told(run.entries):
            if isinstance(told, str):
                messages.append(AssistantMessage(content=[TextPart(text=told)]))
            elif (user := await self._user(told, None)) is not None:
                messages.extend(user.messages)
        return HistoryItem(first_seq=run.first_seq, last_seq=run.last_seq, messages=tuple(messages))

    async def _passed(self, run: _EarlierRun) -> HistoryItem:
        """A turn whose label passed: what its asker wrote in their own words, without an excerpt they quote or what
        their files hold, and what it replied to each (``_told``), nothing it read or called."""
        question = ""
        rest: list[Message] = []
        replied = False
        for told in await self._told(run.entries):
            if isinstance(told, str):
                rest.append(AssistantMessage(content=[TextPart(text=told)]))
                replied = True
                continue
            if told.text_ref is None:
                continue
            words = split_quoted_selection((await self.blob(told.text_ref)).decode("utf-8")).question.strip()
            if told.input_seq is None:
                question = question or words
            elif words:
                rest.append(UserMessage(content=words))
        if not replied:
            rest.append(AssistantMessage(content=[TextPart(text=FOREIGN_TURN_STUB)]))
        return HistoryItem(
            first_seq=run.first_seq,
            last_seq=run.last_seq,
            messages=(UserMessage(content=question or FOREIGN_TURN_STUB), *rest),
            provenance=Attribution(f"another participant's turn in this shared conversation (run {run.run_id})"),
        )

    async def _told(self, entries: Sequence[SessionEntry]) -> list[SessionEntry | str]:
        """The messages of a run and, as text, each reply it finished before the next one, in order: a piece's last text,
        when no call follows it (Node's ``finishedReplies``). Its last text ends the list, whatever it is, once."""
        told: list[SessionEntry | str] = []
        piece: list[ResponseRecord] = []
        for entry in entries:
            if entry.response is not None:
                piece.append(entry.response)
                continue
            for response in reversed(piece):
                if response.tool_calls:
                    break
                if reply := await self._text(response):
                    told.append(reply)
                    piece = []
                    break
            told.append(entry)
        # What is left was never given: the last piece, and before it only what no reply took the place of.
        for response in reversed(piece):
            if last := await self._text(response):
                told.append(last)
                break
        return told

    async def _text(self, response: ResponseRecord) -> str:
        return text_of(decode_assistant(await self.blob(response.message_ref))).strip()


class _EarlierRun:
    """An earlier run as a later one is told of it: the person's messages (its input and their steering, not what the
    run injected) and its responses, in order."""

    def __init__(self) -> None:
        self.run_id: str | None = None
        self.entries: list[SessionEntry] = []
        self.first_seq = 0
        self.last_seq = 0

    def take(self, entry: SessionEntry) -> None:
        if self.run_id is None:
            self.first_seq = entry.seq
        self.last_seq = _last_seq(entry)
        self.run_id = entry.run_id
        if entry.response is not None or (entry.role == "user" and not entry.injected):
            self.entries.append(entry)


def _last_seq(entry: SessionEntry) -> int:
    """The entry's last event: its response's tool outcomes come after it."""
    return max([entry.seq, *(r.seq for r in entry.results.values() if r.seq is not None)])


def _item(
    entry: SessionEntry,
    messages: tuple[Message, ...],
    *,
    own_input: bool = False,
    user_input: bool = False,
    result_labels: dict[str, Labels] | None = None,
    invocations: dict[str, str] | None = None,
) -> HistoryItem:
    return HistoryItem(
        first_seq=entry.seq,
        last_seq=_last_seq(entry),
        messages=messages,
        result_labels=result_labels or {},
        invocations=invocations or {},
        own_input=own_input,
        user_input=user_input,
    )


def replaced_note(item: HistoryItem) -> HistoryItem:
    """A note item once a later note of its key is journaled."""
    return replace(item, messages=(UserMessage(content=note_message([REPLACED_NOTE]), injected=True),), note=None)


def _stub_messages() -> list[Message]:
    return [
        UserMessage(content=FOREIGN_TURN_STUB),
        AssistantMessage(content=[TextPart(text=FOREIGN_TURN_STUB)]),
    ]


def text_of(message: Message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(p.text for p in content if isinstance(p, TextPart))


__all__ = [
    "NoNoteResolver",
    "PlainImportedHistory",
    "TranscriptRenderer",
    "decode_assistant",
    "decode_result",
    "decode_result_meta",
    "decode_result_parts",
    "decode_user_parts",
    "replaced_note",
    "encode_assistant",
    "encode_result",
    "encode_user_parts",
    "result_text",
    "text_of",
]
