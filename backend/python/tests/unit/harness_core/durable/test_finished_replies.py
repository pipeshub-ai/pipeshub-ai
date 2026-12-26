"""What a later run's model is told of an earlier run that people added messages to: each reply the run finished before
the next message, in order, then its last text. The rule is Node's ``finishedReplies``, which the pages and copies use;
``contracts/harness/vectors/finished-replies.json`` holds both to it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from harness_core.context.quoted_selection import FOOTER, HEADER
from harness_core.journal.inline import inline_ref
from harness_core.kernel.core.messages import (
    AssistantMessage,
    TextPart,
    ToolCall,
    UserMessage,
)
from harness_core.kernel.durable.audience import HistoryAudience
from harness_core.kernel.durable.transcript import (
    TranscriptRenderer,
    encode_assistant,
    encode_user_parts,
)
from harness_core.kernel.fold import (
    ResponseRecord,
    SessionEntry,
    SessionState,
    ToolCallRef,
)

from .support import ORG, World

if TYPE_CHECKING:
    from harness_core.context.types import HistoryItem

VECTORS = Path(__file__).parents[6] / "contracts/harness/vectors/finished-replies.json"
CASES: list[dict[str, Any]] = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
STEPS = {"tool_call", "sub_agent", "engine_task", "approval"}
ASKED = "The question"


def _entries(parts: list[dict[str, Any]]) -> list[SessionEntry]:
    """The journal's entries of a run that shows as ``parts``: a step is a call of the response before it."""
    said: list[tuple[str, dict[str, Any], bool]] = []
    for part in parts:
        kind = part["type"]
        if kind in STEPS:
            _, before, _ = said[-1]
            said[-1] = ("text", before, True)
        elif kind == "text" or (kind == "user_input" and part.get("consumed") is not False):
            said.append((kind, part, False))
    entries = [SessionEntry(seq=1, run_id="run-1", role="user", text_ref=inline_ref(ASKED.encode()))]
    for seq, (kind, part, calls) in enumerate(said, start=2):
        if kind == "user_input":
            ref = inline_ref(part["content"].encode())
            content = encode_user_parts(part["read"]) if "read" in part else None
            entries.append(SessionEntry(
                seq=seq, run_id="run-1", role="user", text_ref=ref, input_seq=part["messageSeq"],
                content_ref=inline_ref(content) if content is not None else None,
            ))
            continue
        call = ToolCall(id=f"c{seq}", name="search", arguments={})
        message = AssistantMessage(content=part["content"], tool_calls=[call] if calls else None)
        entries.append(SessionEntry(
            seq=seq, run_id="run-1", role="assistant",
            response=ResponseRecord(
                seq=seq, turn=seq, provider="p", transport="t", message_ref=inline_ref(encode_assistant(message)),
                tool_calls=[ToolCallRef(call_id=call.id, name=call.name, args_digest="d")] if calls else [],
            ),
        ))
    return entries


async def _told(parts: list[dict[str, Any]], *, passed: bool = False) -> HistoryItem:
    audience = HistoryAudience(principal="p_bob", owner="p_ada", own_runs=frozenset(), visible_runs=frozenset({"run-1"}))
    renderer = TranscriptRenderer(
        World().content, cast("Any", None), run_id="run-2", answers_only=True, audience=audience if passed else None
    )
    [item] = await renderer.render_items(SessionState(stream_id=ORG, seq=99, entries=_entries(parts)), "run-2")
    return item


def _lines(item: HistoryItem) -> list[tuple[str, str]]:
    return [
        ("asked" if isinstance(m, UserMessage) else "replied",
         m.content if isinstance(m.content, str) else "".join(p.text for p in m.content if isinstance(p, TextPart)))
        for m in item.messages
    ]


@pytest.mark.parametrize("passed", [False, True], ids=["the person's own run", "another person's that passed"])
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
async def test_a_later_run_is_told_the_replies_the_pages_show(case: dict[str, Any], *, passed: bool) -> None:
    parts = case["parts"]
    kept = [("replied" if parts[i]["type"] == "text" else "asked", parts[i]["content"]) for i in case["earlier"]]
    last = next(p["content"] for p in reversed(parts) if p["type"] == "text")
    item = await _told(parts, passed=passed)
    assert _lines(item) == [("asked", ASKED), *kept, ("replied", last)]
    assert not any(isinstance(m, AssistantMessage) and m.tool_calls for m in item.messages)


@pytest.mark.parametrize("passed", [False, True])
async def test_a_run_that_ended_without_answering_the_last_message_says_each_reply_once(*, passed: bool) -> None:
    ended = [{"type": "text", "content": "One."}, {"type": "user_input", "content": "And two?", "messageSeq": 1}]
    assert _lines(await _told(ended, passed=passed)) == [("asked", ASKED), ("replied", "One."), ("asked", "And two?")]


async def test_another_person_s_added_message_comes_as_its_words_without_its_quote_or_files() -> None:
    read: list[Any] = [TextPart(text="Say quince\nWHAT THE FILE SAYS")]
    parts = [
        {"type": "text", "content": "One."},
        {"type": "user_input", "content": f"{HEADER}QUOTED{FOOTER}Say quince", "messageSeq": 1, "read": read},
        {"type": "text", "content": "Two."},
        {"type": "user_input", "content": f"{HEADER}ONLY A QUOTE{FOOTER}", "messageSeq": 2},
        {"type": "text", "content": "quince", "isFinal": True},
    ]
    told = _lines(await _told(parts, passed=True))
    assert told == [
        ("asked", ASKED), ("replied", "One."), ("asked", "Say quince"), ("replied", "Two."), ("replied", "quince"),
    ]
    # Their own run is given back to them whole, as the run itself had it.
    assert ("asked", "Say quince\nWHAT THE FILE SAYS") in _lines(await _told(parts))
