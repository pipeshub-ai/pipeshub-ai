"""The pre-run memory packet for PipesHub runs (memory v2 B1): Node's serve gate as the ``PacketHost``, the worker's memory
index as the ``PacketSearch``.

Node gates every passage on its ``packet`` path and returns the words it read from the conversation store, so the index
only nominates content keys; the worker cuts the passage the index found out of those words, and only at a passage
boundary the index itself would have written. Content never reaches a log line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, cast

from app.modules.memory_index.index import SaidRange
from app.modules.memory_index.items import PartitionKey
from app.modules.memory_index.passages import passages
from app.modules.memory_index.search import SearchOutcome
from app.utils.error_class import log_failure
from harness_core.journal.types import JournalUnavailable
from harness_core.memories.packet import (
    PacketCandidate,
    PacketOff,
    PacketUnavailable,
    Passage,
    SaidPeriod,
    SearchFound,
)

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Sequence

    from pydantic import JsonValue

    from app.config.configuration_service import ConfigurationService
    from app.harness.journal_node.client import AttemptRoute
    from app.modules.memory_index.search import MemorySearch
    from app.modules.reranker.interface import IReranker

LOGGER = "app.harness.memory_packet"
_PATH = "/memories/packet"
# Node takes at most this many content keys a call (``MAX_PACKET_KEYS``).
_KEYS_PER_CALL = 50


def _spans(text: str) -> set[tuple[int, int]]:
    """The passages the index writes for a part with these words (``MemoryItem.point_spans``)."""
    return {*passages(text), (0, len(text))}


class NodePacketHost:
    """The run's packet gate through Node, with the attempt's token: the run, its person and its conversation are the
    token's, never named by the worker."""

    def __init__(self, route: AttemptRoute, *, via: Literal["push", "tool"] = "push") -> None:
        self._route = route
        self._log = route.log(LOGGER)
        self._via = via

    async def _ask(self, keys: Sequence[str]) -> dict[str, JsonValue] | None:
        body: dict[str, JsonValue] = {"contentKeys": list(keys)}
        # Only the tool names itself: the pre-run packet's body stays what a B1 Node takes.
        if self._via == "tool":
            body["via"] = "tool"
        try:
            response = await self._route.post(_PATH, body=body, operation="memory.packet")
        except JournalUnavailable as exc:
            raise PacketUnavailable("Node unreachable") from exc
        if response.status_code != 200:
            self._log.warning("memory.packet_unavailable", reason=PacketUnavailable.reason_code, status=response.status_code)
            raise PacketUnavailable(f"memory packet route answered {response.status_code}")
        try:
            answer = cast("dict[str, JsonValue]", response.json())
            outcome = answer["outcome"]
        except (KeyError, TypeError, ValueError) as exc:
            raise PacketUnavailable("invalid packet answer from Node") from exc
        if outcome == "off":
            return None
        if outcome != "checked":
            raise PacketUnavailable("memory could not be checked")
        return answer

    async def probe(self) -> int | None:
        answer = await self._ask(())
        if answer is None:
            return None
        seq = answer.get("seq")
        if type(seq) is not int or seq < 0:
            raise PacketUnavailable("invalid packet answer from Node")
        return seq

    async def serve(self, candidates: Sequence[PacketCandidate]) -> Sequence[Passage]:
        keys = list(dict.fromkeys(c.content_key for c in candidates))
        parts: dict[str, dict[str, JsonValue]] = {}
        for start in range(0, len(keys), _KEYS_PER_CALL):
            answer = await self._ask(keys[start:start + _KEYS_PER_CALL])
            if answer is None:
                # Memory turned off for the run since the probe: "off", never "the gate allowed nothing".
                raise PacketOff
            raw = answer.get("parts")
            if not isinstance(raw, list):
                raise PacketUnavailable("invalid packet answer from Node")
            for part in raw:
                if isinstance(part, dict) and isinstance(part.get("contentKey"), str):
                    parts[cast("str", part["contentKey"])] = part
        served: list[Passage] = []
        for candidate in candidates:
            part = parts.get(candidate.content_key)
            if part is None:
                continue
            text, said_at, rests_on = part.get("text"), part.get("saidAt"), part.get("restsOn", [])
            if (
                not isinstance(text, str) or type(said_at) is not int or not isinstance(rests_on, list)
                or not all(isinstance(ref, str) and PacketCandidate.of_ref(ref) is not None for ref in rests_on)
            ):
                raise PacketUnavailable("invalid packet answer from Node")
            # Only a passage the index would write for these words: a stale or forged span is never cut.
            if (candidate.start, candidate.end) not in _spans(text):
                continue
            served.append(Passage(
                candidate, text[candidate.start:candidate.end], str(part.get("speaker") or ""), said_at,
                str(part.get("origin") or "unknown"), tuple(cast("list[str]", rests_on)),
            ))
        return served


class IndexPacketSearch:
    """The person's partition of the worker's memory index (``person:<actor>``), dense and BM25 fused: their own words,
    and their answers too where Node's gate serves those (``speakers``)."""

    def __init__(
        self, search: Callable[[], Awaitable[MemorySearch]], *, org_id: str, actor_id: str, logger: logging.Logger,
        speakers: Sequence[str] = ("user",),
    ) -> None:
        self._search = search
        self._speakers = tuple(speakers)
        self._org_id = org_id
        self._partition = PartitionKey("person", actor_id)
        self._logger = logger

    async def search(self, query: str, seq: int, limit: int, *, said: SaidPeriod | None = None) -> SearchFound:
        period = SaidRange(*said) if said is not None else None
        try:
            answer = await (await self._search()).search(
                self._org_id, self._partition, query, authority_seq=seq, limit=limit, said=period,
                speakers=self._speakers,
            )
        except Exception as e:
            # The store's or the embedder's text can echo the query: never logged.
            log_failure(self._logger, "memory_packet.search_failed", e, include_error_text=False, org_id=self._org_id)
            raise PacketUnavailable("the memory index could not be searched") from e
        outcome = {SearchOutcome.RESULTS: "results", SearchOutcome.NONE: "none"}.get(answer.outcome, "incomplete")
        candidates = tuple(PacketCandidate(f.hit.part_id, *f.hit.span) for f in answer.items)
        outside = frozenset(c for c, f in zip(candidates, answer.items, strict=True) if f.outside_period)
        # Results the index could not vouch for (lagging, rebuilding, a leg down): what it found is given, but it never
        # stands for "nothing else".
        return SearchFound(outcome, candidates, complete=not answer.reasons, outside=outside)  # type: ignore[arg-type]




class SearchRanker:
    """The reranker search would use for the org now (its AI mode), and only that choice: none of search's floors or
    cuts, which are tuned for documents and could turn a real match into "none". A Private mode's local cross-encoder
    for an English query; otherwise the deployment's hosted service while the admin's ``ENABLE_SEARCH_RERANK`` is on;
    otherwise none. A mode that cannot be read is no rerank, never the hosted service."""

    def __init__(self, config_service: ConfigurationService, org_id: str) -> None:
        self._config = config_service
        self._org_id = org_id

    async def order(self, query: str, texts: Sequence[str]) -> Sequence[int]:
        reranker = await self._reranker(query)
        if reranker is None:
            return range(len(texts))
        return [hit.index for hit in await reranker.rerank(query, texts)]

    async def _reranker(self, query: str) -> IReranker | None:
        from app.ai_mode.runtime import shared_resolver
        from app.modules.reranker.factory import reranker_for_class
        from app.modules.retrieval.evidence_plan import hosted_reranker, query_language

        try:
            resolved = await shared_resolver(self._config).resolve_for_chat(self._org_id)
        except Exception:  # the mode unread: nothing is sent anywhere, the fused order stands
            return None
        if resolved.private:
            return reranker_for_class(resolved.policy.reranker_class, self._config) if query_language(query) == "en" else None
        return await hosted_reranker(self._config)


__all__ = ["IndexPacketSearch", "NodePacketHost", "SearchRanker"]
