"""Suggested next questions after a durable answer (UX5 D-6), an after-run step: the run ends at once.

While the attempt still holds its lease, the step reserves the call on the run's ledger (only a leased attempt may);
once the terminal commit has landed, it asks the run's own model, with a small output limit under P4.17's bounds, and
settles that reservation (a settlement needs no lease). The model sees only the user's question and the final
answer, so a suggestion can say nothing the person was not shown. The suggestions go to the activity bus (a waiting
browser wakes) and to Node, which keeps them with the run for a reload. A call that fails or misses its deadline
offers nothing and changes nothing else.

A run may also end with a block of answer choices (ids and a label, never a record's title), offered by the deployment's
extension only when the run made no call that is not read-only. It is kept with the run beside the suggestions, only by a
Node that names ``followups_answer_choices``; the activity bus never carries it, so what a reader sees of it is decided
when it is read, for that reader.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, cast

from harness_core.activity import shared_redactor
from harness_core.budget.metered import ReservedCall, ReservesAhead
from harness_core.journal.types import FOLLOWUPS, FOLLOWUPS_ANSWER_CHOICES, LiveFrame
from harness_core.kernel.core.messages import UserMessage
from harness_core.models.transport_model import TransportModel

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from pydantic import JsonValue

    from harness_core.journal.ports import LiveSinkPort
    from harness_core.journal.types import Claim
    from harness_core.kernel.core.messages import Message
    from harness_core.kernel.core.responses import ModelResponse
    from harness_core.kernel.durable.ports import AfterRunStep, RunEnding
    from harness_core.logs import HarnessLog
    from harness_core.models.transports.base import LLMTransport

FOLLOWUPS_STEP: Final = "followups"
FOLLOWUPS_KIND: Final = "followups"
# Enough for three short questions and a reasoning model's brief thought; a call that spends it all offers nothing.
OUTPUT_TOKENS: Final = 384
DEADLINE_S: Final = 10.0
# The reservation outlives the call it holds for, so a slow provider is still settled on it.
RESERVATION_TTL_S: Final = 60
MAX_ITEMS: Final = 3
MIN_ITEMS: Final = 2
MAX_CHARS: Final = 160
SHOWN_CHARS: Final = 6000

SYSTEM: Final = (
    "You suggest what the user could ask next in a conversation with an assistant. Reply with only a JSON array of "
    "two or three short follow-up questions or requests the user might send next, in the same language as the "
    "user's question, each under 120 characters, specific to the answer, written as the user would type them. "
    "Do not repeat the question, do not answer anything, and add nothing outside the JSON array."
)


class FollowupsSink(Protocol):
    """Where the suggestions are kept for the run (Node, with the attempt's token)."""

    async def deliver(self, items: Sequence[str], choices: Mapping[str, JsonValue] | None = None) -> bool: ...


CHOICES_DEADLINE_S: Final = 5.0


def _bounded(text: str) -> str:
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS] + "…"


def parse_followups(text: str, question: str) -> list[str]:
    """Two or three distinct, trimmed suggestions from the model's reply; none when fewer than two survive."""
    found = re.search(r"\[[\s\S]*\]", text)
    raw: object = None
    if found is not None:
        try:
            raw = json.loads(found.group(0))
        except ValueError:
            raw = None
    candidates: list[object] = (
        cast("list[object]", raw)
        if isinstance(raw, list)
        else [line.lstrip("-*0123456789. ").strip() for line in text.splitlines()]
    )
    redact = shared_redactor()
    seen = {question.strip().casefold()}
    items: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        shown = redact(" ".join(item.split()).strip(" \"'"))
        if not shown or len(shown) > MAX_CHARS or shown.casefold() in seen:
            continue
        seen.add(shown.casefold())
        items.append(shown)
        if len(items) == MAX_ITEMS:
            break
    return items if len(items) >= MIN_ITEMS else []


@dataclass(frozen=True)
class _Prepared:
    messages: list[Message]
    reserved: ReservedCall | None
    ending: RunEnding | None = None


class FollowupsStep:
    """``AfterRunStep``: 2–3 suggestions after an answered top-level run."""

    key = FOLLOWUPS_STEP

    def __init__(
        self,
        transport: LLMTransport,
        *,
        question: str,
        run_id: str,
        fence: int,
        bus: LiveSinkPort | None,
        sink: FollowupsSink | None,
        log: HarnessLog,
        deadline_s: float = DEADLINE_S,
        offer: Callable[[RunEnding], Awaitable[dict[str, JsonValue] | None]] | None = None,
    ) -> None:
        base = TransportModel(transport, purpose="structured").output_limits()
        self._limit = min(OUTPUT_TOKENS, base.structured) if base.structured else OUTPUT_TOKENS
        bounded = dataclasses.replace(base, structured=self._limit, repetition=True)
        self._transport = transport
        self._model = TransportModel(transport, purpose="structured", limits=bounded)
        self._question = question
        self._run_id = run_id
        self._fence = fence
        self._bus = bus
        self._sink = sink
        self._log = log
        self._deadline_s = deadline_s
        self._offer = offer

    async def prepare(self, ending: RunEnding) -> object | None:
        answer = ending.answer if ending.answer is not None else (ending.texts[-1] if ending.texts else "")
        if ending.outcome != "answered" or not answer.strip() or not self._question.strip():
            return None
        prompt = f"User's question:\n{_bounded(self._question)}\n\nAssistant's answer:\n{_bounded(answer)}"
        messages: list[Message] = [UserMessage(content=prompt)]
        if not isinstance(self._transport, ReservesAhead):
            return _Prepared(messages, None, ending)
        reserved = await self._transport.reserve_ahead(
            messages, SYSTEM, max_output_tokens=self._wire_limit(), ttl_s=RESERVATION_TTL_S
        )
        return _Prepared(messages, reserved, ending)

    async def run(self, prepared: object) -> None:
        assert isinstance(prepared, _Prepared)
        choices = await self._choices(prepared.ending)
        items: list[str] = []
        try:
            # In this task, so a deadline lands inside the call and its reservation is released there.
            async with asyncio.timeout(self._deadline_s):
                response = await self._call(prepared)
            items = parse_followups(response.message.text or "", self._question)
        except TimeoutError:
            self._log.info("followups.skipped", reason="deadline")
        except Exception:
            # The block does not depend on the suggestions; the error still reaches the kernel, which logs it.
            if choices is not None:
                await self._deliver([], choices)
            raise
        self._log.info("followups.offered", count=len(items), choices=choices is not None)
        if items or choices is not None:
            await self._deliver(items, choices)

    async def discard(self, prepared: object) -> None:
        if isinstance(prepared, _Prepared) and prepared.reserved is not None:
            assert isinstance(self._transport, ReservesAhead)
            await self._transport.release_reserved(prepared.reserved)

    def _wire_limit(self) -> int | None:
        return self._limit if self._transport.accepts_output_limit else None

    async def _call(self, prepared: _Prepared) -> ModelResponse:
        if prepared.reserved is None:
            return await self._model.complete(prepared.messages, system=SYSTEM)
        assert isinstance(self._transport, ReservesAhead)
        return await self._transport.complete_reserved(
            prepared.reserved, prepared.messages, system=SYSTEM, max_output_tokens=self._wire_limit()
        )

    async def _choices(self, ending: RunEnding | None) -> dict[str, JsonValue] | None:
        """The run's block of answer choices; ``None`` when none is offered or the offer fails or is slow. Cancellation
        propagates."""
        if self._offer is None or ending is None:
            return None
        try:
            async with asyncio.timeout(CHOICES_DEADLINE_S):
                return await self._offer(ending)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log.info("followups.choices_skipped", errorType=type(exc).__name__)
            return None

    async def _deliver(self, items: list[str], choices: dict[str, JsonValue] | None = None) -> None:
        data: dict[str, JsonValue] = {"items": [{"text": item} for item in items]}
        if self._bus is not None and items:
            try:
                await self._bus.publish(LiveFrame(self._run_id, self._fence, 0, 0, FOLLOWUPS_KIND, data))  # pyright: ignore[reportArgumentType]
            except Exception as exc:
                self._log.info("followups.unpublished", errorType=type(exc).__name__)
        if self._sink is not None:
            try:
                kept = await (
                    self._sink.deliver(items, choices) if choices is not None else self._sink.deliver(items)
                )
            except Exception as exc:
                self._log.warning("followups.unkept", errorType=type(exc).__name__)
                return
            if not kept:
                self._log.warning("followups.unkept", reason="refused")


def followups_steps(
    transport: LLMTransport | None,
    *,
    claim: Claim,
    question: str,
    enabled: bool,
    child: bool,
    bus: LiveSinkPort | None,
    sink: FollowupsSink | None,
    log: HarnessLog,
    offer: Callable[[RunEnding], Awaitable[dict[str, JsonValue] | None]] | None = None,
) -> list[AfterRunStep]:
    """The step for a top-level run whose org has suggestions on and whose model has a transport. A Node that does
    not keep suggestions (UX2's handshake) gets none sent; the browser still sees them on the activity bus."""
    if not enabled or child or transport is None:
        return []
    kept = sink if claim.journal_accepts(FOLLOWUPS) else None
    # A block is kept only by a Node that names its feature; any other Node is sent the suggestions alone, as before.
    offered = offer if kept is not None and claim.journal_accepts(FOLLOWUPS_ANSWER_CHOICES) else None
    return [
        FollowupsStep(
            transport,
            question=question,
            run_id=claim.run_id,
            fence=claim.fence,
            bus=bus,
            sink=kept,
            log=log,
            offer=offered,
        )
    ]


__all__ = ["FOLLOWUPS_KIND", "FOLLOWUPS_STEP", "FollowupsSink", "FollowupsStep", "followups_steps", "parse_followups"]
