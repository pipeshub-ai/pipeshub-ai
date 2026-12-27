"""Lasting facts a person mentions in passing, proposed as memories after their turn (ADR-MEM-02).

``remember`` keeps what the model decides to keep while it works; in a busy turn, and on a turn the coding engine
answers, a fact said in passing ("I am the CTO of PipesHub, what should I work on next?") was lost. This post-run
step reads the person's own message of the turn once the run has answered and proposes the lasting facts about them
it states, through the same memory route as ``remember``: Node caps the turn's proposals, and its settlement keeps or
holds each by the org's review policy and the turn's integrity (ADR-MEM-01), exactly as for the tool.

It runs before the run's terminal commit, because settlement happens there; the person already has the answer. One
deadline bounds the whole pass (the memory reads, the call, the proposals), and the call is on the run's own
transport (charged to the run's ledger): a pass that fails, times out or answers nonsense proposes nothing and never
changes how the run ends. Only the person's own words are read, never a document or a tool's result, so content an
outsider wrote cannot plant a memory.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from typing import TYPE_CHECKING, Final, cast

from app.harness.assembly.code_task import CODE_TASK, REMEMBER_FIELD
from harness_core.activity import shared_redactor
from harness_core.context.thread_text import typed_question
from harness_core.contracts.generated.policy_data import RELEASE_DEFAULTS
from harness_core.kernel.core.messages import UserMessage
from harness_core.memories.standing import UNTRUSTED_SOURCE, typed_text
from harness_core.memories.tool import REMEMBER_TOOL
from harness_core.memories.types import MemoryProposal, MemoryRefused, MemoryUnavailable
from harness_core.models.transport_model import TransportModel

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import JsonValue

    from harness_core.kernel.durable.ports import PostRunStep, RunEnding
    from harness_core.logs import HarnessLog
    from harness_core.memories.ports import MemorySource
    from harness_core.memories.types import MemoryKind, MemoryScope
    from harness_core.models.transports.base import LLMTransport

MEMORY_EXTRACTION_STEP: Final = "memory_extraction"
# A few facts in one sentence each; a reasoning model's brief thought fits beside them.
OUTPUT_TOKENS: Final = 320
# The whole pass: the memory reads, the call and the proposals all fit in it, so a slow Node delays nothing longer.
DEADLINE_S: Final = 8.0
FACTS_PER_TURN: Final = 3
SHOWN_CHARS: Final = 4000

SYSTEM: Final = (
    "You find lasting facts and preferences about the user in the message they just sent to an assistant, so later "
    "conversations can use them. Keep only what will still be true and useful later and is about the user: their "
    "role or title, company, team, what they are responsible for or working on over time, where they are or their "
    "time zone, languages, the tools they use, and how they like answers (format, length, tone). Keep such a fact "
    "even when the user mentions it in passing while asking for something else. Do not keep details of the task "
    "itself, one-off requests, questions, facts about other people, anything the known list already says, secrets or "
    "credentials, or health, religion, politics, sexuality or other sensitive personal details unless the user asks "
    "you to keep them. When the message corrects a known fact that has an id, give that id as `replaces`. Write each "
    "fact as one short sentence in the third person about the user, in the user's language. Reply with only JSON: "
    '{"memories": [{"content": "...", "kind": "fact"|"preference", "replaces": "<id or omit>"}]}, at most '
    f"{FACTS_PER_TURN} items, and an empty list when there is nothing lasting."
)

_KINDS: Final = frozenset({"fact", "preference"})


@dataclasses.dataclass(frozen=True)
class Fact:
    content: str
    kind: MemoryKind
    replaces: str | None = None


def _bounded(text: str) -> str:
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS] + "…"


def _key(text: str) -> str:
    """Case, spacing, quotes and sentence punctuation aside, never the symbols of a name: ``C++``, ``C#`` and
    ``Node.js`` stay three facts."""
    plain = re.sub(r"[\"'`“”‘’()\[\]]", " ", text.casefold())
    return " ".join(re.sub(r"[.,;:!?…]+(?=\s|$)", " ", plain).split())


def _contents(items: object) -> list[str]:
    found: list[str] = []
    for item in items if isinstance(items, list) else []:
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(content, str):
            found.append(content)
    return found


def proposed_in_turn(ending: RunEnding) -> list[str]:
    """What the run's own calls proposed: ``remember``'s items and a hand-off's ``code_task`` ``remember`` list."""
    found: list[str] = []
    for call in ending.tool_calls:
        if call.name == REMEMBER_TOOL:
            found += _contents(call.arguments.get("memories"))
        elif call.name == CODE_TASK:
            found += _contents(call.arguments.get(REMEMBER_FIELD))
    return found


def parse_memories(
    text: str,
    known: Sequence[str],
    replaceable: Mapping[str, str] | None = None,
    this_turn: Sequence[str] = (),
) -> list[Fact]:
    """The model's facts, each one sentence within the memory limit, none known already and none carrying a secret;
    ``replaces`` kept only when it names a user-scope memory in ``replaceable``: one the run was given (Node retires
    it as superseded) or one this turn proposed (Node withdraws that pending proposal and stores the fact alone)."""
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
    kept_keys = {_key(k) for k in this_turn}
    kept: list[Fact] = []
    for item in cast("list[object]", items):
        if not isinstance(item, dict):
            continue
        fields = cast("dict[str, object]", item)
        content, kind, replaces = fields.get("content"), fields.get("kind", "fact"), fields.get("replaces")
        if not isinstance(content, str) or not isinstance(kind, str) or kind not in _KINDS:
            continue
        shown = " ".join(content.split()).strip(" \"'")
        key = _key(shown)
        # A fact the redactor changes held a secret: it is dropped, never kept with the secret masked.
        if not key or len(shown) > RELEASE_DEFAULTS.memory.max_chars or redact(shown) != shown:
            continue
        named = replaces if isinstance(replaces, str) and replaceable and replaces in replaceable else None
        # A correction is kept although its words are known (both "lives in London" and "lives in Paris" were): it
        # retires what it names. One that restates its own target changes nothing; one this turn already proposed is
        # proposed once.
        correcting = named is not None and _key(cast("Mapping[str, str]", replaceable)[named]) != key
        if key in kept_keys or (key in seen and not correcting):
            continue
        seen.add(key)
        kept_keys.add(key)
        kept.append(Fact(shown, cast("MemoryKind", kind), named))
        if len(kept) == FACTS_PER_TURN:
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
        typed_only: bool = False,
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
        self._typed_only = typed_only

    async def run(self, ending: RunEnding) -> JsonValue:
        if ending.outcome != "answered" or not self._message.strip():
            return {"proposed": 0, "skipped": "not_answered"}
        proposed: list[int] = [0]
        try:
            async with asyncio.timeout(self._deadline_s):
                return await self._extract(ending, proposed)
        except TimeoutError:
            self._log.info("memory.extraction_skipped", reason="deadline", proposed=proposed[0])
            return {"proposed": proposed[0], "skipped": "deadline"}

    async def _extract(self, ending: RunEnding, proposed: list[int]) -> JsonValue:
        try:
            recalled = await self._source.known()
            turn = await self._source.turn_proposals()
        except MemoryUnavailable:
            # Not knowing what the person already has is not "nothing known": the pass could propose it again.
            self._log.info("memory.extraction_skipped", reason="memory_unavailable", proposed=0)
            return {"proposed": 0, "skipped": "memory_unavailable"}
        # A correction may replace a user memory the run was given or one this turn proposed (Node allows both).
        given = {m.memory_id: m.content for m in [*recalled, *turn] if m.scope == "user"}
        # Memory v2 F: a call's raw arguments may be quoted text the guard refused; Node's turn list holds only what
        # was actually proposed.
        ran = [] if self._typed_only else proposed_in_turn(ending)
        known = [*given.values(), *(m.content for m in turn if m.scope != "user"), *ran]
        listed = [f"- [{mid}] {content}" for mid, content in given.items()]
        listed += [f"- {c}" for c in known[len(given) :]]
        prompt = (
            "Known about the user already:\n"
            + ("\n".join(listed) if listed else "(nothing yet)")
            + f"\n\nThe user's message:\n{_bounded(self._message)}"
        )
        response = await self._model.complete([UserMessage(content=prompt)], system=SYSTEM)
        this_turn = [*(m.content for m in turn), *ran]
        facts = parse_memories(response.message.text or "", known, given, this_turn)
        for fact in facts:
            try:
                await self._source.propose(
                    MemoryProposal(content=fact.content, kind=fact.kind, scope="user", replaces=fact.replaces)
                )
            except MemoryRefused as exc:
                if exc.detail == UNTRUSTED_SOURCE:
                    # Memory v2 F: this one rests on quoted words; the turn's other facts may not.
                    continue
                self._log.info("memory.extraction_stopped", reason=type(exc).__name__)
                break
            except MemoryUnavailable as exc:
                # The turn's cap reached, or Node unreachable: what was proposed stays, the rest is not tried.
                self._log.info("memory.extraction_stopped", reason=type(exc).__name__)
                break
            proposed[0] += 1
        self._log.info("memory.extracted", found=len(facts), proposed=proposed[0])
        return {"proposed": proposed[0]}


def memory_extraction_steps(
    transport: LLMTransport | None,
    source: MemorySource | None,
    write_scopes: Sequence[MemoryScope],
    *,
    message: str,
    child: bool,
    fired: bool,
    log: HarnessLog,
    typed_only: bool = False,
) -> list[PostRunStep]:
    """The step for a person's own top-level turn whose run may write user memories; none for a child run, a run a
    schedule or event fired (no one wrote its message), or a run with no memory route or user scope. ``typed_only``
    (memory v2 F, ADR-MEM-06 E5): the pass is shown only what the person typed, each quoted range a fixed marker. What a Slack thread says before the question
    is never shown to it."""
    message = typed_text(message) if typed_only else typed_question(message)
    if transport is None or source is None or "user" not in write_scopes or child or fired or not message.strip():
        return []
    return [MemoryExtractionStep(transport, source, message=message, log=log, typed_only=typed_only)]


__all__ = [
    "FACTS_PER_TURN",
    "MEMORY_EXTRACTION_STEP",
    "Fact",
    "MemoryExtractionStep",
    "memory_extraction_steps",
    "parse_memories",
    "proposed_in_turn",
]
