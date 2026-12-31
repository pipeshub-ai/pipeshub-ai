"""The membership token: what lets a first-index write skip the membership resync that follows it, safely.

A first index writes its points with the membership arrays (and scope fields) it read before embedding. The resync after the write
re-reads the graph and writes the arrays again, which is a full-record ``set_payload`` that changes nothing in the common case. It
may be skipped only if no membership operation touched the virtual record in between. This module is how a run learns that.

* **A token per fresh virtual record.** The run opens ``b:<uuid>`` under the virtual record's key right after it mints the id, before
  anything names the id. Every membership operation that can write points under a virtual record first *bumps* the key (``s:<uuid>``,
  only if the key exists, never creating it). Before skipping, the run confirms the key still holds the token it opened. A lost,
  expired, changed or unreadable key never confirms, so the skip is refused.
* **The refused mark.** A bump the store refused cannot be seen by a run that has not been told. So a refused bump writes a fresh uuid
  to one graph document (``membership-refused-mark`` in ``syncPoints``), the run reads it before opening (an absent mark is seeded) and
  again before skipping, and skips only if the two reads are equal. A missing or unreadable mark never matches.
* **Two stores for the key.** Redis (``REDIS_MODE`` standalone, cluster or inprocess) or, with ``REDIS_MODE=postgres``, ``pg_state``.

``bump_before_write`` is the one way to publish a bump. It sends at most one bump per virtual record per outermost scope, so a bump
point nested in another (a sync inside ``VectorStore.apply``) adds nothing.

Rollout: the bumps and the mark writes are always on. ``VECTOR_MEMBERSHIP_RESYNC_SKIP`` gates only the open, the mark reads, the
confirm and the skip, and is off by default; it is turned on only once no process that does not bump is left in the fleet.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from app import platform_events
from app.config.constants.arangodb import CollectionNames
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.pg_state import PgState
    from app.services.redis.connection_provider import IRedisConnectionProvider

logger = logging.getLogger(__name__)

ENV_RESYNC_SKIP = "VECTOR_MEMBERSHIP_RESYNC_SKIP"
#: The id of the one ``syncPoints`` document that holds the refused mark.
REFUSED_MARK_ID = "membership-refused-mark"
#: How long one try of an open, a bump or a confirm may take, and how many tries a bump gets.
STORE_CALL_TIMEOUT_S = 0.5
BUMP_TRIES = 2
BUMP_RETRY_JITTER_S = 0.1
#: The key lives from the mint to the confirm (plus this much, on Redis); a key nobody confirms lives to ``token_ttl_seconds()``.
CONFIRMED_KEY_TTL_S = 600
OPENED_TOKEN_PREFIX = "b:"
BUMPED_PREFIX = "s:"

@dataclass
class _Wiring:
    """What this process registered (``register``) and which one-time log lines it has written: one object, so nothing is a module global."""

    graph: IGraphDBProvider | None = None
    config_service: ConfigurationService | None = None
    no_writer_logged: bool = False
    inprocess_logged: bool = False


_wiring = _Wiring()

#: The closed label sets of the three counters (the operators' exporter serves only these values).
RESYNC_OUTCOMES = frozenset(
    {"skipped", "changed", "store_unknown", "refused_mark", "differs", "not_opened", "deferred", "mark_timeout"}
)
MARK_RESULTS = frozenset({"written", "failed"})


class _Counted:
    """A count announced as a platform event (``announce``) that also keeps its own totals, which the operators' exporter reads
    (``metrics_snapshot``)."""

    def __init__(self, announce: Callable[..., None], initial: Sequence[tuple[str, ...]] = ((),)) -> None:
        self._announce = announce
        # Every series the counter can have starts at 0, so the exporter serves a baseline before the first event: an ``increase()`` over a
        # series that first appears at 1 and stays there is 0, and the alert on it would never fire.
        self.totals: dict[tuple[str, ...], float] = dict.fromkeys(initial, 0.0)

    def inc(self, *labels: str, value: float = 1.0) -> None:
        self._announce(*labels, value=value)
        self.totals[labels] = self.totals.get(labels, 0.0) + value


def _resync_finished(outcome: str, *, value: float) -> None:
    platform_events.emit("vector.membership.resync_finished", outcome=outcome, count=value)


def _bump_failed(*, value: float) -> None:
    platform_events.emit("vector.membership.bump_failed", count=value)


def _refused_mark_written(result: str, *, value: float) -> None:
    platform_events.emit("vector.membership.refused_mark_written", result=result, count=value)


membership_resync = _Counted(_resync_finished, sorted((o,) for o in RESYNC_OUTCOMES))
bump_failed = _Counted(_bump_failed)
refused_mark_writes = _Counted(_refused_mark_written, sorted((r,) for r in MARK_RESULTS))


def metrics_snapshot() -> dict[str, list[list[object]]]:
    """This process's totals of the three counters, as the operators' exporter takes them (``{name: [[labels], value], ...}``)."""
    out: dict[str, list[list[object]]] = {}
    for name, counter in (
        ("pipeshub_membership_resync_total", membership_resync),
        ("pipeshub_membership_seq_bump_failed_total", bump_failed),
        ("pipeshub_membership_refused_mark_total", refused_mark_writes),
    ):
        if counter.totals:
            out[name] = [[list(labels), value] for labels, value in counter.totals.items()]
    return out


def resync_skip_enabled() -> bool:
    """Whether a first-index run may open a token and skip its resync: ``VECTOR_MEMBERSHIP_RESYNC_SKIP`` says on, and the tokens are
    shared. With ``REDIS_MODE=inprocess`` they live in each process's own memory, so a bump made by another process (a second worker,
    ``scope_projection``) would never be seen: the skip is refused there, with a log line once."""
    if os.getenv(ENV_RESYNC_SKIP, "off").strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    from app.services.redis.connection_provider_factory import default_redis_mode

    if default_redis_mode() == "inprocess":
        if not _wiring.inprocess_logged:
            _wiring.inprocess_logged = True
            logger.warning("%s is on but REDIS_MODE=inprocess keeps the membership tokens per process: the skip stays off", ENV_RESYNC_SKIP)
        return False
    return True


def token_ttl_seconds() -> int:
    """The life of an unconfirmed key: the longest a record's embedding may run, plus ten minutes."""
    from app.services.messaging.config import messaging_env

    return int(messaging_env.embed_record_ceiling_seconds) + 600


class MembershipSeqStore(Protocol):
    """One key per virtual record that moves only when a membership operation touches the record.

    Contract: ``open_token`` creates the key (only if absent) and returns the token it holds, or None when the key exists.
    ``bump`` changes the value of the keys that exist and never creates one. ``confirm_token`` is a write that is True only if the key
    still holds ``token`` at that moment. Every method may raise: a caller treats an exception as "unknown", never as "unchanged"."""

    async def open_token(self, vrid: str) -> str | None: ...

    async def confirm_token(self, vrid: str, token: str) -> bool: ...

    async def bump(self, vrids: Sequence[str]) -> None: ...


_CONFIRM_LUA = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "redis.call('SET', KEYS[1], ARGV[1], 'XX', 'EX', ARGV[2]) return 1 else return 0 end"
)


class RedisMembershipSeq:
    """The key in Redis. Every command touches one key, so it runs on a cluster; a Redis that serves reads but refuses writes fails the
    open, the bump and the confirm (the confirm is a script that writes), which refuses the skip."""

    def __init__(self, provider_for: Callable[[], Awaitable[IRedisConnectionProvider]]) -> None:
        # a client belongs to one event loop, and the provider is resolved from the stored Redis configuration, so both are asked each call
        self._provider_for = provider_for

    @staticmethod
    def _key(provider: IRedisConnectionProvider, vrid: str) -> str:
        return f"{provider.key_namespace}membership-token:{vrid}"

    async def open_token(self, vrid: str) -> str | None:
        provider = await self._provider_for()
        token = OPENED_TOKEN_PREFIX + uuid.uuid4().hex
        won = await provider.get_client().set(self._key(provider, vrid), token, nx=True, ex=token_ttl_seconds())
        return token if won else None

    async def confirm_token(self, vrid: str, token: str) -> bool:
        provider = await self._provider_for()
        return bool(await provider.get_client().eval(_CONFIRM_LUA, 1, self._key(provider, vrid), token, CONFIRMED_KEY_TTL_S))

    async def bump(self, vrids: Sequence[str]) -> None:
        provider = await self._provider_for()
        value = BUMPED_PREFIX + uuid.uuid4().hex
        async with provider.get_client().pipeline(transaction=False) as pipe:
            for vrid in vrids:
                pipe.set(self._key(provider, vrid), value, xx=True, keepttl=True)
            await pipe.execute()


class PgMembershipSeq:
    """The key in ``pg_state`` (``REDIS_MODE=postgres``): each method is one statement (see ``PgState.mtoken_*``)."""

    def __init__(self, state: PgState | None = None) -> None:
        if state is None:
            from app.services.pg_state import PgState

            state = PgState()
        self._state = state

    async def open_token(self, vrid: str) -> str | None:
        token = uuid.uuid4().hex
        return (OPENED_TOKEN_PREFIX + token) if await self._state.mtoken_open(vrid, token, token_ttl_seconds()) else None

    async def confirm_token(self, vrid: str, token: str) -> bool:
        return bool(await self._state.mtoken_confirm(vrid, token))

    async def bump(self, vrids: Sequence[str]) -> None:
        await self._state.mtoken_bump(sorted(set(vrids)), uuid.uuid4().hex)


def set_redis_config_source(config_service: ConfigurationService | None) -> None:
    """Register where the Redis connection comes from: its stored configuration (host and credentials are kept there, not in the
    environment). Called with the mark writer, where a vector store is wired. There is no other way to find Redis: without a source
    registered, ``membership_seq()`` raises when Redis is the store."""
    _wiring.config_service = config_service


def register(graph_provider: IGraphDBProvider | None, config_service: ConfigurationService | None) -> None:
    """The one wiring call: tell this process where the refused mark lives (the graph) and where Redis is configured. Every object that
    can reach a bump point calls it when it is built (``VectorStore`` and ``IndexingPipeline``), so a process that can bump has both."""
    # A later object built without one of them (a test double, a tool) must not undo what a good one registered: that would turn every
    # later bump into a refused bump whose mark write fails too.
    if graph_provider is None or config_service is None:
        logger.warning("membership_seq.register ignored a missing %s: the registration already held stays", "graph provider" if graph_provider is None else "config service")
    if graph_provider is not None:
        set_refused_mark_writer(graph_provider)
    if config_service is not None:
        set_redis_config_source(config_service)


class MembershipFenceUnavailable(RuntimeError):
    """A bump was refused and the refused mark could not be written either, so nothing tells a first-index run in flight that membership
    is about to change. Raised before the write it would have fenced, whatever this process's own skip setting (a mixed fleet has skipping readers beside writers that do not); the caller's own failure path retries.

    Stamped ``timeout`` or ``unavailable`` (``error_class.mark_error``) when both stores were only slow or out of reach, so a caller can
    tell that outage from a store that refused the write or a missing registration, which stay ``internal``."""


class NoRedisConfigSource(RuntimeError):
    """A membership token store was asked for before any process wiring registered where Redis is configured."""


async def _redis_provider(source: ConfigurationService) -> IRedisConnectionProvider:
    from app.services.redis.config import RedisConnectionConfig
    from app.services.redis.connection_provider_factory import (
        get_prepared_redis_provider,
    )

    return await get_prepared_redis_provider(RedisConnectionConfig.from_redis_config(await source.get_redis_config(raise_on_error=True)))


def membership_seq() -> MembershipSeqStore:
    """The store of this deployment's tokens: ``pg_state`` when the state lives in PostgreSQL, the Redis provider (built from the
    stored Redis configuration) otherwise. Raises ``NoRedisConfigSource`` when Redis is the store and none is registered."""
    from app.services.redis.connection_provider_factory import uses_pg_state

    if uses_pg_state():
        return PgMembershipSeq()
    source = _wiring.config_service
    if source is None:
        raise NoRedisConfigSource("no Redis configuration source is registered for the membership token store")
    return RedisMembershipSeq(lambda: _redis_provider(source))


# ---- the refused mark -----------------------------------------------------------------------------------------------------------
def set_refused_mark_writer(graph_provider: IGraphDBProvider | None) -> None:
    """Register the graph provider that stores the refused mark. Called where a vector store is wired to its graph provider, so every
    process that can run a bump point has one."""
    _wiring.graph = graph_provider


async def refused_mark() -> str | None:
    """The current refused mark (a key seek on the primary), or None when no mark was ever written. Raises on a read error, which the
    caller treats as "no skip"."""
    graph = _wiring.graph
    if graph is None:
        raise RuntimeError("no refused-mark graph provider is registered")
    doc = await graph.get_document(REFUSED_MARK_ID, CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    mark = (doc or {}).get("mark")
    return mark if isinstance(mark, str) and mark else None


async def write_refused_mark() -> str | None:
    """Write a fresh uuid as the mark (one write, however many virtual records the refused bump named). Returns it, or None when the
    write did not land; it never raises."""
    mark, _ = await _try_refused_mark()
    return mark


async def _try_refused_mark() -> tuple[str | None, str]:
    """``write_refused_mark``, with the class of the failure (one of ``error_class.ERROR_CLASSES``) beside a mark of None; the class is
    empty when the write landed. A missing writer and a write the graph did not acknowledge are ``internal``: neither says it was an outage."""
    graph = _wiring.graph
    if graph is None:
        if not _wiring.no_writer_logged:
            _wiring.no_writer_logged = True
            logger.error("A membership token bump was refused and no refused-mark writer is registered: skips of in-flight records are not stopped")
        refused_mark_writes.inc("failed")
        return None, "internal"
    mark = uuid.uuid4().hex
    try:
        async with asyncio.timeout(MARK_READ_TIMEOUT_S):
            ok = await graph.batch_upsert_nodes([{"id": REFUSED_MARK_ID, "mark": mark}], CollectionNames.SYNC_POINTS.value)
    except Exception as exc:
        error_class.log_failure(logger, "membership.refused_mark.write_failed", exc, include_error_text=False)
        refused_mark_writes.inc("failed")
        return None, error_class.classify_error(exc)
    # The provider contract is True on success, False when refused and None on error: only a positive acknowledgement counts.
    if ok is not True:
        log_event(logger, "membership.refused_mark.write_refused", level=logging.ERROR, result=repr(ok))
        refused_mark_writes.inc("failed")
        return None, "internal"
    refused_mark_writes.inc("written")
    return mark, ""


# ---- bumps ----------------------------------------------------------------------------------------------------------------------
#: The virtual records a bump was sent for in the outermost scope of this task (None outside any scope).
_sent: ContextVar[set[str] | None] = ContextVar("membership_bumps_sent", default=None)


async def _publish(vrids: list[str], orgs: Sequence[str] | None) -> None:
    """Two tries of 0.5 s; if the store does not take it, count it and write the refused mark. Raises only ``MembershipFenceUnavailable``
    (when the mark could not be written either) and cancellation."""
    # Why the last try failed, as its class and type only (a driver's text can quote what was sent): a try cut at the timeout reads
    # ``timeout``, a store that is down ``unavailable``, one that refuses the write by its own error type. The exception is not kept.
    why: dict[str, str] = {}
    bump_failures: set[str] = set()  # the class of every try, for the fence error: a refused try is a fault even if the next one times out
    for attempt in range(BUMP_TRIES):
        try:
            async with asyncio.timeout(STORE_CALL_TIMEOUT_S):
                await membership_seq().bump(vrids)
            return
        except Exception as exc:
            why = {"error_class": error_class.classify_error(exc), "error_type": type(exc).__name__}
            bump_failures.add(why["error_class"])
            if attempt + 1 < BUMP_TRIES:
                await asyncio.sleep(random.uniform(0, BUMP_RETRY_JITTER_S))
    bump_failed.inc()
    logger.warning(
        "A membership token bump for %d virtual record(s) was not published; the refused mark is written", len(vrids), extra=why
    )
    if orgs:
        # a graph that keeps its nodes per organisation holds one mark per org: the one of each org whose points are written
        from app.core.org_context import for_org

        written = []
        for org in orgs:
            with for_org(org, job="membership_refused_mark"):
                written.append(await _try_refused_mark())
    else:
        written = [await _try_refused_mark()]
    mark_failures = {failure for mark, failure in written if mark is None}
    if mark_failures:
        # Both fences failed: a first-index run that opened before this change could still pass both skip checks. The write does not go
        # ahead unfenced, whether or not this process itself skips: a mixed fleet has skipping readers beside writers that do not.
        unfenced = MembershipFenceUnavailable("a membership token bump was refused and the refused mark was not written")
        # An outage only when every failure behind it was one: a refused write beside a timeout is still a fault to look at.
        failures = mark_failures | bump_failures
        if failures <= {"timeout", "unavailable"}:
            error_class.mark_error(unfenced, "timeout" if failures == {"timeout"} else "unavailable")
        raise unfenced


@asynccontextmanager
async def bump_before_write(vrids: Sequence[str], *, orgs: Sequence[str] | None = None) -> AsyncIterator[None]:
    """Publish one bump for ``vrids`` (those not already bumped in this scope), then run the block that writes their points.

    The outermost use opens the scope; a use inside it bumps only the virtual records the scope has not. No flag gates it, and it adds
    no timeout of its own to the block. ``orgs`` names the organisations whose points the block writes when none is bound (a refused
    bump then writes the mark in each of them)."""
    outer = _sent.get()
    sent: set[str] = outer if outer is not None else set()
    handle = _sent.set(sent) if outer is None else None
    try:
        todo = [v for v in dict.fromkeys(vrids) if v and v not in sent]
        if todo:
            await _publish(todo, orgs)
            sent.update(todo)
        yield
    finally:
        if handle is not None:
            _sent.reset(handle)


#: The time a first-index run may spend reading (or seeding) the refused mark before it gives up on a token.
MARK_READ_TIMEOUT_S = 2.0


async def open_first_index_token(vrid: str, *, deferred: bool = False) -> tuple[str, str] | None:
    """The token and refused mark for a first-index run, or None when it cannot skip.

    A ``deferred`` run (its page count is not known yet, so the record keeps the copy it names until a late check lets it through)
    opens nothing: it is the least exercised path and stays on today's resync.

    Called once, right after the run minted ``vrid`` and before anything names it. Order matters: the mark is read first (an absent mark
    is seeded with a fresh uuid, so the value held is never None), then the token is opened, so every refusal that could matter is
    written after the value held. Off unless ``VECTOR_MEMBERSHIP_RESYNC_SKIP`` is on. Never raises."""
    if not resync_skip_enabled():
        return None
    if deferred:
        membership_resync.inc("deferred")
        return None
    try:
        async with asyncio.timeout(MARK_READ_TIMEOUT_S):
            mark = await refused_mark()
            if mark is None:
                mark = await write_refused_mark()
    except TimeoutError:
        # a graph too slow to answer: the run takes no token and resyncs as it always did
        membership_resync.inc("mark_timeout")
        return None
    except Exception:
        mark = None
    token: str | None = None
    if mark is not None:
        try:
            async with asyncio.timeout(STORE_CALL_TIMEOUT_S):
                token = await membership_seq().open_token(vrid)
        except Exception:
            token = None
    if token is None or mark is None:
        membership_resync.inc("not_opened")
        return None
    return token, mark
