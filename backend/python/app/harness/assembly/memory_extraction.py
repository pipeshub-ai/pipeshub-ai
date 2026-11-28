"""Lasting facts a person mentions in passing, proposed as memories after their turn (ADR-MEM-02).

``remember`` keeps what the model decides to keep while it works; in a busy turn, and on a turn the coding engine
answers, a fact said in passing ("I am the CTO of PipesHub, what should I work on next?") was lost. This post-run
step reads the person's own message of the turn once the run has answered and proposes the lasting facts about them
it states, through the same memory route as ``remember``: Node caps the run's proposals, and its settlement keeps or
holds each by the org's review policy and the turn's integrity (ADR-MEM-01), exactly as for the tool.

It runs before the run's terminal commit, because settlement happens there; the person already has the answer. The
call is on the run's own transport (charged to the run's ledger), bounded by a short deadline and output limit: a call
that fails, times out or answers nonsense proposes nothing and never changes how the run ends. Only the person's own
words are read, never a document or a tool's result, so content an outsider wrote cannot plant a memory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from typing import TYPE_CHECKING, Final, cast

from harness_core.activity import shared_redactor
from harness_core.kernel.core.messages import UserMessage
from harness_core.memories.tool import REMEMBER_TOOL
from harness_core.memories.types import MemoryProposal, MemoryRefused, MemoryUnavailable
from harness_core.models.transport_model import TransportModel

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

    from harness_core.kernel.durable.ports import PostRunStep, RunEnding
    from harness_core.logs import HarnessLog
    from harness_core.memories.ports import MemorySource
    from harness_core.memories.types import MemoryKind, MemoryScope
    from harness_core.models.transports.base import LLMTransport

MEMORY_EXTRACTION_STEP: Final = "memory_extraction"
# A few facts in one sentence each; a reasoning model's brief thought fits beside them.
OUTPUT_TOKENS: Final = 320
DEADLINE_S: Final = 8.0
MAX_MEMORIES: Final = 3
MAX_CHARS: Final = 240
SHOWN_CHARS: Final = 4000

SYSTEM: Final = (
    "You find lasting facts and preferences about the user in the message they just sent to an assistant, so later "
    "conversations can use them. Keep only what will still be true and useful later and is about the user: their "
    "role or title, company, team, what they are responsible for or working on over time, where they are or their "
    "time zone, languages, the tools they use, and how they like answers (format, length, tone). Keep such a fact "
    "even when the user mentions it in passing while asking for something else. Do not keep details of the task "
    "itself, one-off requests, questions, facts about other people, anything already in the known list, secrets or "
    "credentials, or health, religion, politics, sexuality or other sensitive personal details unless the user asks "
    "you to keep them. Write each fact as one short sentence in the third person about the user, in the user's "
    'language. Reply with only JSON: {"memories": [{"content": "...", "kind": "fact"|"preference"}]}, at most '
    f"{MAX_MEMORIES} items, and an empty list when there is nothing lasting."
)

_KINDS: Final = frozenset({"fact", "preference"})


def _bounded(text: str) -> str:
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS] + "…"


def _key(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def proposed_in_turn(ending: RunEnding) -> list[str]:
    """What the run's own ``remember`` calls proposed: the pass never proposes one of them again."""
    found: list[str] = []
    for call in ending.tool_calls:
        if call.name != REMEMBER_TOOL:
            continue
        items = call.arguments.get("memories")
        for item in items if isinstance(items, list) else []:
            content = item.get("content") if isinstance(item, dict) else None
            if isinstance(content, str):
                found.append(content)
    return found


def parse_memories(text: str, known: Sequence[str]) -> list[tuple[str, MemoryKind]]:
    """The model's facts, each one sentence within the limit, none known already and none carrying a secret."""
    found = re.search(r"\{[\s\S]*\}", text)
    raw: object = None
    if found is not None:
        try:
            raw = json.loads(found.group(0))
        except ValueError:
            raw = None
    items = cast("dict[str, object]", raw).get("memories") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    redact = shared_redactor()
    seen = {_key(k) for k in known}
    kept: list[tuple[str, MemoryKind]] = []
    for item in cast("list[object]", items):
        if not isinstance(item, dict):
            continue
        content = cast("dict[str, object]", item).get("content")
        kind = cast("dict[str, object]", item).get("kind", "fact")
        if not isinstance(content, str) or kind not in _KINDS:
            continue
        shown = " ".join(content.split()).strip(" \"'")
        key = _key(shown)
        # A fact the redactor changes held a secret: it is dropped, never kept with the secret masked.
        if not shown or len(shown) > MAX_CHARS or redact(shown) != shown or not key:
            continue
        if any(key == s or key in s or s in key for s in seen):
            continue
        seen.add(key)
        kept.append((shown, cast("MemoryKind", kind)))
        if len(kept) == MAX_MEMORIES:
            break
    return kept


class MemoryExtractionStep:
    """``PostRunStep``: up to three lasting facts from the person's message, proposed as their memories."""

    key = MEMORY_EXTRACTION_STEP

    def __init__(
        self,
        transport: LLMTransport,
        source: MemorySource,
        *,
        message: str,
        log: HarnessLog,
        deadline_s: float = DEADLINE_S,
    ) -> None:
        base = TransportModel(transport, purpose="structured").output_limits()
        limit = min(OUTPUT_TOKENS, base.structured) if base.structured else OUTPUT_TOKENS
        self._model = TransportModel(
            transport, purpose="structured", limits=dataclasses.replace(base, structured=limit, repetition=True)
        )
        self._source = source
        self._message = message
        self._log = log
        self._deadline_s = deadline_s

    async def run(self, ending: RunEnding) -> JsonValue:
        if ending.outcome != "answered" or not self._message.strip():
            return {"proposed": 0, "skipped": "not_answered"}
        try:
            recalled = [m.content for m in await self._source.recall() if m.scope == "user"]
        except MemoryUnavailable:
            recalled = []
        known = [*recalled, *proposed_in_turn(ending)]
        prompt = (
            "Known about the user already:\n"
            + ("\n".join(f"- {k}" for k in known) if known else "(nothing yet)")
            + f"\n\nThe user's message:\n{_bounded(self._message)}"
        )
        try:
            async with asyncio.timeout(self._deadline_s):
                response = await self._model.complete([UserMessage(content=prompt)], system=SYSTEM)
        except TimeoutError:
            self._log.info("memory.extraction_skipped", reason="deadline")
            return {"proposed": 0, "skipped": "deadline"}
        facts = parse_memories(response.message.text or "", known)
        proposed = 0
        for content, kind in facts:
            try:
                await self._source.propose(MemoryProposal(content=content, kind=kind, scope="user"))
            except (MemoryRefused, MemoryUnavailable) as exc:
                # The run's cap reached, or Node unreachable: what was proposed stays, the rest is not tried.
                self._log.info("memory.extraction_stopped", reason=type(exc).__name__)
                break
            proposed += 1
        self._log.info("memory.extracted", found=len(facts), proposed=proposed)
        return {"proposed": proposed}


def memory_extraction_steps(
    transport: LLMTransport | None,
    source: MemorySource | None,
    write_scopes: Sequence[MemoryScope],
    *,
    message: str,
    child: bool,
    fired: bool,
    log: HarnessLog,
) -> list[PostRunStep]:
    """The step for a person's own top-level turn whose run may write user memories; none for a child run, a run a
    schedule or event fired (no one wrote its message), or a run with no memory route or user scope."""
    if transport is None or source is None or "user" not in write_scopes or child or fired or not message.strip():
        return []
    return [MemoryExtractionStep(transport, source, message=message, log=log)]


__all__ = [
    "MEMORY_EXTRACTION_STEP",
    "MemoryExtractionStep",
    "memory_extraction_steps",
    "parse_memories",
    "proposed_in_turn",
]
