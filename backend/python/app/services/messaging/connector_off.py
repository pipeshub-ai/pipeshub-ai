"""Settling, at read time, record events of connectors that are turned off or gone.

The record handler skips a newRecord/updateRecord/reindexRecord whose connector
is inactive (writing AUTO_INDEX_OFF) or deleted (writing nothing). When such a
connector has a large backlog, every one of those events still took a buffer
slot, a dispatch slot and an index permit just to be skipped. The consumers
hand each batch they read to a ``ConnectorOffFilter`` first, and acknowledge
whatever it settled without buffering it.

The consumers depend on this protocol only, so they stay free of graph code;
the implementation lives with the indexing service
(``app.modules.indexing.connector_off_events``).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from app.core.envelope import ctx_of
from app.core.org_context import bind_optional
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Sequence
    from logging import Logger

    from app.services.messaging.config import StreamMessage


@dataclass
class ConnectorOffResult:
    """Which messages of a batch were settled, by their position in it.

    A settled message has had every write the handler would have made for it
    already made, so the consumer only has to acknowledge it.
    """

    settled: frozenset[int] = frozenset()
    # (connectorId, "off" | "removed") -> count.
    by_connector: Counter[tuple[str, str]] = field(default_factory=Counter)


def describe_connector_off(messages: Sequence[StreamMessage]) -> str:
    """``connector=count`` for the per-pass summary line."""
    counts = Counter(str(m.payload.get("connectorId")) for m in messages)
    return ", ".join(f"{connector_id}={count}" for connector_id, count in sorted(counts.items()))


@runtime_checkable
class ConnectorOffFilter(Protocol):
    async def settle(self, messages: Sequence[StreamMessage]) -> ConnectorOffResult:
        """Settle the messages the record handler would skip only because their
        connector is off or gone.

        Called with the messages of one org, under that org bound.

        Must not raise, and must settle nothing it is unsure of: a connector or
        record that cannot be read leaves its messages to the normal path.
        """
        ...


async def settle_connector_off(
    connector_off_filter: ConnectorOffFilter | None,
    messages: Sequence[StreamMessage | None],
    logger: Logger,
) -> ConnectorOffResult:
    """Run the filter over the parseable messages of a batch, never raising.

    Positions in the result refer to ``messages``, unparseable ones included.
    The read loops run with no org bound, so each org's messages are settled
    under that org, as the handler would bind it. A message with no org of its
    own is left to the handler, which fails it closed before any write.
    """
    if connector_off_filter is None:
        return ConnectorOffResult()
    groups: dict[str, list[int]] = {}
    for i, message in enumerate(messages):
        ctx = ctx_of(message) if message is not None else None
        if ctx is not None and ctx.org_id:
            groups.setdefault(ctx.org_id, []).append(i)
    settled: set[int] = set()
    by_connector: Counter[tuple[str, str]] = Counter()
    for positions in groups.values():
        try:
            with bind_optional(ctx_of(messages[positions[0]])):
                result = await connector_off_filter.settle([messages[i] for i in positions])  # type: ignore[misc]
        except Exception as e:
            logger.warning(
                "Could not check this batch for events of turned-off connectors; "
                "it goes through the normal path: %s", error_text(e),
            )
            continue
        settled.update(positions[i] for i in result.settled if 0 <= i < len(positions))
        by_connector.update(result.by_connector)
    return ConnectorOffResult(settled=frozenset(settled), by_connector=by_connector)
