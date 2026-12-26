"""Protocols and configuration for consumer-side fair scheduling.

Kept broker-agnostic and message-agnostic on purpose: everything here is
plain data plus two small Protocols, so the Kafka and Redis Streams indexing
consumers (and any downstream build composing its own key/weight logic) can
all share one contract without importing anything broker-specific.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence

    from app.services.messaging.config import StreamMessage
    from app.services.messaging.scheduling.drr_scheduler import DRRScheduler

# A fairness key addresses one level per configured key field, outermost
# first -- ``("org-7", "connector-42")``. Tuples rather than a joined string
# so the scheduler can be fair *between* levels: an org with fifty
# connectors must not get fifty times the share of an org with one.
FairnessKey = tuple[str, ...]


@runtime_checkable
class FairnessKeyExtractor(Protocol):
    """Extracts the fairness grouping key from a message.

    ``orgId`` groups by customer; ``connectorId`` groups by the individual
    connector instance, which is what separates one user's sync from
    another's inside a single org.
    """

    def extract(self, message: "StreamMessage") -> FairnessKey: ...


@runtime_checkable
class WeightProvider(Protocol):
    """Per-key DRR quantum (weight).

    Consulted on every dispatch turn, so a key's share can change at runtime
    without restarting the consumer. The default here is a flat weight for
    every key; an implementation that varies weight per key is injected
    through the messaging factory and needs no change to this module.

    ``key`` is the prefix identifying the level being weighted, so an
    implementation can give one org a larger share without also reweighting
    the connectors inside it: it is called with ``("org-7",)`` when choosing
    between orgs and ``("org-7", "connector-42")`` when choosing between that
    org's connectors. With ``FairSchedulerConfig.tier_level`` on it is also
    called with ``("org-7", "connector-42", "heavy")`` when choosing between
    a connector's heavy and light queues.
    """

    def quantum_for(self, key: FairnessKey) -> int: ...


class EnqueueResult(Enum):
    """Outcome of :meth:`DRRScheduler.enqueue`, distinguishing the two ways a
    caller must react to a full buffer.

    ``ENTITY_FULL`` means only one key is backed up; ``BUFFER_FULL`` means the
    scheduler is at capacity across every key. Both tell the caller to stop
    reading the source it came from -- they are distinguished so the caller
    can log and meter them apart, and so a lane-aware read loop can stop only
    the lane that filled rather than every lane.
    """

    ACCEPTED = "accepted"
    ENTITY_FULL = "entity_full"
    BUFFER_FULL = "buffer_full"


@dataclass(frozen=True)
class FairSchedulerConfig:
    """Fair-scheduling knobs, read once at consumer startup from
    :class:`~app.services.messaging.config.MessagingEnvConfig`.

    Buffer sizes are deliberately modest: a buffered item holds a fully
    parsed envelope (a connector can ship a record's whole body inline), so
    the buffer is a real memory commitment, not a free queue. A full buffer
    stops reads; it never drops or re-publishes a message.
    ``max_per_entity_messages`` caps the innermost *entity* key (the last
    of ``key_fields``), so each connector gets its own allowance rather
    than sharing one per org -- and, with ``tier_level`` on, one allowance
    across its heavy and light queues rather than one each.

    This dataclass defaults to disabled so that constructing a consumer
    without a config -- tests, direct instantiation -- keeps the pre-existing
    FIFO path. Production wiring goes through ``MessagingFactory``, which
    builds this from the environment; see
    ``MessagingEnvConfig.fair_scheduling_enabled`` for the shipped default.
    """

    enabled: bool = False
    # Outermost level first. ``orgId`` separates customers; ``connectorId``
    # separates individual users' syncs within one customer -- every user in
    # an org shares its ``orgId``, so grouping by org alone gives a
    # single-org install exactly one queue and no fairness at all.
    key_fields: tuple[str, ...] = ("orgId", "connectorId")
    default_quantum: int = 1
    max_buffered_messages: int = 2000
    max_per_entity_messages: int = 500
    # Kafka only. Last-resort escape for a delivery that never resolves its
    # watermark claim: without it, one such offset stalls every later commit
    # on its partition until the process restarts. The Redis Streams consumer
    # keeps a held entry for as long as it owns it (see its
    # ``__sweep_stale_buffered``).
    max_dwell_seconds: float = 900.0
    # Allow several messages from one Kafka partition to be processed at
    # once. Off by default: it is safe only once the commit watermark is in
    # use (out-of-order completion within a partition is exactly what the
    # watermark exists for), and it replaces per-partition serialisation
    # with per-record serialisation, which is a real change in what the
    # consumer guarantees. See the Kafka consumer's dispatch phase.
    parallel_partitions: bool = False
    # Split every entity's queue into one leaf per document tier (heavy /
    # light) below the configured key fields. The dispatcher only ever
    # inspects the head of a leaf, so without this a connector whose next
    # record is a heavy attachment that cannot be admitted yet would hide
    # every light page and issue queued behind it. The scheduler itself
    # stays tier-agnostic: it only sees the depths below.
    tier_level: bool = True
    # Kafka only. Messages read past a connector at its cap are remembered by
    # position (partition, offset) rather than held, up to this many across
    # every connector; past it the lane stops as it did before. 0 keeps the
    # earlier behaviour of parking whole messages within the buffer.
    max_remembered_positions: int = 0
    # Each org's share of the buffer while other orgs have work: the buffer divided by the orgs with work, never less
    # than this; one org alone keeps this many places free for the next. 0 turns the share off (one org may fill the
    # buffer, and a second org's events wait until it drains), so a bulk sync in one org cannot hold every place.
    org_share_floor: int = 0

    @property
    def entity_depth(self) -> int:
        """Key levels that identify an entity for the per-entity cap."""
        return max(1, len(self.key_fields))

    @property
    def key_depth(self) -> int:
        """Levels a fully-qualified fairness key has, tier level included."""
        return self.entity_depth + (1 if self.tier_level else 0)


class SlotPlan(Protocol):
    def allows(self, key: FairnessKey) -> bool: ...


class SlotPlanner(Protocol):
    """What a consumer asks of its slot planner; ``SlotShare`` is the default."""

    def started(self, token: Hashable, key: FairnessKey, pool: str) -> None: ...

    def admitted(self, token: Hashable) -> None: ...

    def finished(self, token: Hashable) -> None: ...

    def plan(
        self,
        backlogged: Iterable[FairnessKey],
        pool_of: Callable[[FairnessKey], str],
        limit_of: Callable[[str], int],
    ) -> SlotPlan: ...


@dataclass(frozen=True)
class IndexingFairness:
    """Optional parts the record consumer takes from the services module's ``indexing_fairness``; each None or empty
    field leaves the consumer's own behaviour as it is."""

    key_fields: tuple[str, ...]
    key_extractor: FairnessKeyExtractor
    weights: WeightProvider | None = None
    # (entity_depth, weights) -> planner; None keeps SlotShare.
    planner: Callable[[int, WeightProvider | None], SlotPlanner] | None = None
    # (key, scheduler) -> (bucket, places left in that shared bucket), or None for no limit on the key.
    buffer_room: Callable[[FairnessKey, DRRScheduler], tuple[Hashable, int] | None] | None = None
    # Most entries one Redis Streams read pass may take from the extra topics together; None for no limit.
    extra_read_budget: Callable[[DRRScheduler], int | None] | None = None
    # Told entered/left by the consumer's admission backlog.
    observer: object | None = None
    extra_topics: tuple[str, ...] = ()
    # PostgreSQL only: (free places, handlers in flight per topic) -> (topic, most rows) claim steps, in order.
    claim_steps: Callable[[int, Mapping[str, int]], Sequence[tuple[str, int]]] | None = None
