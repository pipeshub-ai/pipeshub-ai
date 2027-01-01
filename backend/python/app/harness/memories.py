"""Governed memory for PipesHub runs (P7.3): Node's memory routes as a ``MemorySource``,
and what the run journals about what it was given.

Node decided at admission, with the actor's own credential, which memories the
run may be given and which scopes it may propose to (``x.pipeshub.memory``);
the worker only asks for the pinned memories' content and posts proposals, with
its attempt token. Content never reaches a log line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from app.harness.contracts.generated.pipeshub.event_catalog import EVENT_MODELS
from app.harness.journal_node.client import error_code
from harness_core.contracts import validate_contract
from harness_core.journal.types import JournalUnavailable, NewEvent
from harness_core.memories.recall import MEMORY_SLOT
from harness_core.memories.render import epoch_ms
from harness_core.memories.types import (
    MEMORY_KINDS,
    MEMORY_SCOPES,
    ForgetApproval,
    MemoryProposal,
    MemoryRefused,
    MemoryUnavailable,
    ProposedMemory,
    RecalledMemory,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    import httpx
    from pydantic import BaseModel, JsonValue

    from app.harness.journal_node.client import AttemptRoute
    from harness_core.memories.types import MemoryScope

LOGGER = "app.harness.memories"
RECALLED_EVENT = "x.pipeshub.memory.recalled"
RUN_NOTICE = "x.pipeshub.run.notice"
# A Node that accepts the notice below from a worker names this on its claims; an older Node refuses the code.
MEMORY_UNAVAILABLE_NOTICE = "memory_unavailable_notice"
# A Node that serves the pre-run memory packet's gate names this on its claims (memory v2 B1); a worker pushes none
# under any other.
MEMORY_PACKET = "memory_packet"
# Named with it when the gate also serves the person's answers that rest on their own words alone: the packet then searches both.
MEMORY_PACKET_ANSWERS = "memory_packet_answers"
# A Node whose deployment turned the standing layer's rule on names this (memory v2 F): the worker keeps nothing from
# quoted text, no directive the person did not type, and shows the after-turn pass only the typed text.
MEMORY_STANDING = "memory_standing"
_PATH = "/memories"
# Memory v2 F: the read an after-turn pass makes; Node leaves out no memory a waiting correction withdraws and so never
# fails it on that scan. Never served to a model.
_KNOWN: dict[str, str | int] = {"known": "true"}


def _segment(memory_id: str) -> str:
    """The model names the id: one path segment, every character encoded, so no id reaches another route."""
    return quote(memory_id, safe="")


def _proposed(item: Mapping[str, JsonValue]) -> RecalledMemory:
    """A proposal this turn made, as Node lists it: no label, since it is not settled yet."""
    scope, kind = item.get("scope"), item.get("kind")
    if scope not in MEMORY_SCOPES or kind not in MEMORY_KINDS:
        raise ValueError("invalid proposal from Node")
    return RecalledMemory(memory_id=str(item["memoryId"]), scope=scope, kind=kind, content=str(item["content"]))


def _recalled(item: Mapping[str, JsonValue], *, unnamed_reads: bool) -> RecalledMemory:
    scope, kind = item.get("scope"), item.get("kind")
    label = item.get("label")
    if scope not in MEMORY_SCOPES or kind not in MEMORY_KINDS or not isinstance(label, dict):
        raise MemoryUnavailable("invalid memory from Node")
    if unnamed_reads and isinstance(item.get("unnamedReads"), bool):
        # Beside the label, whose strict form an older worker would refuse with it.
        label = {**label, "unnamedReads": item["unnamedReads"]}
    return RecalledMemory(
        memory_id=str(item["memoryId"]),
        scope=scope,
        kind=kind,
        content=str(item["content"]),
        label=cast("dict[str, JsonValue]", label),
        # Reader first: a Node that does not send it yet, or sends something else, leaves it unknown.
        learned_at=epoch_ms(item.get("createdAt")),
    )


class NodeMemorySource:
    """One attempt's memory: the run's pinned memories and its proposals, through Node."""

    def __init__(self, route: AttemptRoute, *, unnamed_reads: bool = False, known_query: bool = False) -> None:
        """``unnamed_reads``: the claim's journal accepts ``LABEL_UNNAMED_READS``. Without it what Node says of them is
        left out, which reads as not known: with two Node versions running, the run's event may reach the older one,
        which refuses a label that has the field. ``known_query``: the claim names ``MEMORY_STANDING``, whose Node
        takes ``known``; an older Node refuses the field, and withdraws nothing, so its plain read is the same."""
        self._route = route
        self._unnamed_reads = unnamed_reads
        self._known = _KNOWN if known_query else None
        self._log = route.log(LOGGER)

    async def recall(self) -> Sequence[RecalledMemory]:
        return await self._memories("memory.recall")

    async def known(self) -> Sequence[RecalledMemory]:
        return await self._memories("memory.known", params=self._known)

    async def _memories(self, operation: str, params: dict[str, str | int] | None = None) -> Sequence[RecalledMemory]:
        response = await self._call(lambda: self._route.get(_PATH, params=params, operation=operation))
        if response.status_code != 200:
            raise self._refusal(response, operation)
        try:
            items = cast("list[dict[str, JsonValue]]", response.json()["memories"])
            return [_recalled(item, unnamed_reads=self._unnamed_reads) for item in items]
        except (KeyError, TypeError, ValueError) as exc:
            self._log.warning("memory.unavailable", reason=MemoryUnavailable.reason_code, operation=operation)
            raise MemoryUnavailable("invalid recall answer from Node") from exc

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        response = await self._call(
            lambda: self._route.get(f"{_PATH}/search", params={"q": query}, operation="memory.search")
        )
        if response.status_code == 503:
            raise MemoryUnavailable("memory search is not available here")
        if response.status_code != 200:
            raise self._refusal(response, "memory.search")
        try:
            items = cast("list[dict[str, JsonValue]]", response.json()["memories"])
            return [_recalled(item, unnamed_reads=self._unnamed_reads) for item in items]
        except (KeyError, TypeError, ValueError) as exc:
            self._log.warning("memory.unavailable", reason=MemoryUnavailable.reason_code, operation="memory.search")
            raise MemoryUnavailable("invalid search answer from Node") from exc

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        response = await self._call(lambda: self._route.get(_PATH, params=self._known, operation="memory.turn_proposals"))
        if response.status_code != 200:
            raise self._refusal(response, "memory.turn_proposals")
        try:
            # A Node from before ADR-MEM-02 answers no ``proposed``: nothing is known to have been proposed.
            items = cast("list[dict[str, JsonValue]]", response.json().get("proposed", []))
            return [_proposed(item) for item in items]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise MemoryUnavailable("invalid turn proposals from Node") from exc

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory:
        body: dict[str, JsonValue] = {"content": proposal.content, "kind": proposal.kind, "scope": proposal.scope}
        if proposal.replaces is not None:
            body["replaces"] = proposal.replaces
        response = await self._call(lambda: self._route.post(_PATH, body=body, operation="memory.propose"))
        if response.status_code != 200:
            raise self._refusal(response, "memory.propose")
        try:
            data = response.json()
            proposed = ProposedMemory(str(data["memoryId"]), str(data["status"]), bool(data["created"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise MemoryUnavailable("invalid proposal answer from Node") from exc
        self._log.info(
            "memory.proposed",
            memoryId=proposed.memory_id,
            scope=proposal.scope,
            kind=proposal.kind,
            created=proposed.created,
            replaces=proposal.replaces,
        )
        return proposed

    async def forgettable(self, memory_id: str) -> MemoryScope:
        response = await self._call(
            lambda: self._route.get(f"{_PATH}/{_segment(memory_id)}/forgettable", operation="memory.forgettable")
        )
        if response.status_code == 503:
            raise MemoryUnavailable("forgetting is not available here")
        if response.status_code != 200:
            raise self._refusal(response, "memory.forgettable")
        try:
            scope = response.json()["scope"]
        except (KeyError, TypeError, ValueError) as exc:
            raise MemoryUnavailable("invalid forgettable answer from Node") from exc
        if scope not in ("user", "session"):
            raise MemoryUnavailable("invalid forgettable answer from Node")
        return cast("MemoryScope", scope)

    async def forget_approved(self, memory_id: str, approval: ForgetApproval) -> bool:
        body: dict[str, JsonValue] = {
            "interactionId": approval.interaction_id,
            "callArgsDigest": approval.call_args_digest,
            **({"calledAs": approval.called_as} if approval.called_as else {}),
        }
        response = await self._call(
            lambda: self._route.post(f"{_PATH}/{_segment(memory_id)}/forget", body=body, operation="memory.forget")
        )
        if response.status_code == 503:
            raise MemoryUnavailable("forgetting is not available here")
        if response.status_code != 200:
            raise self._refusal(response, "memory.forget")
        try:
            forgotten = bool(response.json()["forgotten"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MemoryUnavailable("invalid forget answer from Node") from exc
        self._log.info("memory.forgotten", memoryId=memory_id, forgotten=forgotten)
        return forgotten

    async def _call(self, send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
        try:
            return await send()
        except JournalUnavailable as exc:
            raise MemoryUnavailable("Node unreachable") from exc

    def _refusal(self, response: httpx.Response, operation: str) -> Exception:
        code = error_code(response)
        status = response.status_code
        if code.startswith("MEMORY_"):
            self._log.warning("memory.refused", reason=MemoryRefused.reason_code, detail=code, operation=operation)
            return MemoryRefused(code)
        self._log.warning(
            "memory.unavailable", reason=MemoryUnavailable.reason_code, status=status, detail=code or None, operation=operation
        )
        return MemoryUnavailable(f"memory route answered {status}")


def recalled_data(slots: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    """``x.pipeshub.memory.recalled`` data from the pre-run slot: what the run was given (ids, scope, kind,
    label; never the content), for the timeline and the run's own-work label. None: it was given nothing."""
    slot = slots.get(MEMORY_SLOT)
    if not isinstance(slot, dict) or not slot.get("entries"):
        return None
    return {
        "entries": slot["entries"],
        "chars": slot.get("chars", 0),
        "truncated": bool(slot.get("truncated", False)),
    }


def memory_unchecked_after_admission(slots: Mapping[str, JsonValue]) -> bool:
    """Whether the run's recall found memory unavailable after its admission had checked it (the person not told yet)."""
    slot = slots.get(MEMORY_SLOT)
    return isinstance(slot, dict) and slot.get("unavailable") is True and slot.get("atAdmission") is not True


def memory_unavailable_notice() -> NewEvent:
    """The notice that the run's memory could not be checked after its admission (``x.pipeshub.run.notice``), the
    same for a loop run and an engine run; Node writes it when it could not check at admission."""
    data: dict[str, JsonValue] = {"code": "memory_unavailable"}
    model = EVENT_MODELS[RUN_NOTICE]
    _ = validate_contract(cast("type[BaseModel]", model.model_fields["data"].annotation), data)
    return NewEvent(RUN_NOTICE, data, critical=False)


def recalled_event_for(memories: Sequence[RecalledMemory], chars: int, *, truncated: bool) -> NewEvent | None:
    """The event for a run given memories outside the pre-run (an engine run's first turn), schema-checked."""
    if not memories:
        return None
    entries: list[JsonValue] = [
        {"memoryId": m.memory_id, "scope": m.scope, "kind": m.kind, "label": dict(m.label)} for m in memories
    ]
    data: dict[str, JsonValue] = {"entries": entries, "chars": chars, "truncated": truncated}
    model = EVENT_MODELS[RECALLED_EVENT]
    _ = validate_contract(cast("type[BaseModel]", model.model_fields["data"].annotation), data)
    return NewEvent(RECALLED_EVENT, data, critical=False)


def source_free(memories: Sequence[RecalledMemory]) -> list[RecalledMemory]:
    """The memories derived from no record: the only ones an engine run is given (its files would carry the
    rest to viewers its label cannot name, P2.5a FW-4)."""
    return [m for m in memories if m.label.get("complete") is True and m.label.get("sources") == []]


__all__ = [
    "MEMORY_PACKET",
    "MEMORY_PACKET_ANSWERS",
    "MEMORY_STANDING",
    "MEMORY_UNAVAILABLE_NOTICE",
    "RECALLED_EVENT",
    "NodeMemorySource",
    "memory_unavailable_notice",
    "memory_unchecked_after_admission",
    "recalled_data",
    "recalled_event_for",
    "source_free",
]
