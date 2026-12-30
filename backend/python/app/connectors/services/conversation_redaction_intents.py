"""The records a connector or knowledge base delete removes, kept until their text has left the org's conversations and
their stored model results (``paid_results_cleanup``) are purged.

A connector or knowledge base delete removes its records with one graph cascade and names none of them afterwards, so
the ids are listed before it (``connector_record_ids``, and ``connector_container_ids`` for the connector itself and its
record groups, which answers name too) and recorded here first: a delete whose ids cannot be
recorded does not start. Once the cascade returned, whatever its outcome, the intent is armed and settled at once:
the ids the graph no longer holds are redacted through Node (``redact_record_text``), then their stored model results are
purged, also when the redaction failed; the ids whose purge failed or ran out of time stay in the intent. Ids the graph
still holds stay in it while the connector is still being deleted (a cascade that stopped part way can leave records a
later listing no longer finds), and go once the connector is gone or its delete was reverted. An attempt that failed or
died leaves its intents to the next one, which settles them with its own. What is left once the connector is gone goes
with the late-write sweep, minutes after the delete; the ``conversationRecordRedaction`` janitor task settles any other,
an unarmed one once it is a day old (its delete died before it returned).

A record's own delete (``deleteRecord``) leaves a ``confirmed`` entry here when its consumer gives it up: refused for its
age after an outage, or out of attempts. Its id is redacted whatever the graph holds, and its results are purged only if
the graph does not hold it.

Under the janitor's own key-value directory, which the connectors service writes on every store.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import (
    NO_CHANGE,
    delete_config_confirmed,
    update_config_changed,
)
from app.config.constants.arangodb import CollectionNames
from app.connectors.services import paid_results_cleanup
from app.core.org_context import for_org
from app.modules.indexing.conversation_redaction import (
    gone_container_ids,
    gone_record_ids,
    redact_record_text,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Sequence
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.node_call import NodeTransport

DIRECTORY = "/services/janitor/conversationRecordRedaction/pending/"
# Record ids in one entry: well inside every key-value store's value limit.
CHUNK = 5000
# An entry never armed is settled once this old: its delete died before the cascade returned.
STALE_MS = 24 * 3600 * 1000
# How long one pass over what a gone connector's delete left may take: the late-write sweep has other connectors.
LEFT_SECONDS = 300.0
# A connector or knowledge base whose delete has not finished.
_DELETING = "DELETING"


class RedactionIntentError(RuntimeError):
    """The key-value store did not record the intent; the delete must not start."""


async def record_redaction_intent(
    config_service: ConfigurationService, *, org_id: str, connector_id: str, record_ids: Sequence[str],
    container_ids: Sequence[str] = (), armed: bool = False, confirmed: bool = False, event_id: str | None = None,
) -> list[str]:
    """Record the ids before the graph delete (``armed`` once it is over: the janitor settles the entries at once;
    ``container_ids``, the connector and its record groups, go in entries of their own; ``confirmed`` for a delete that already happened,
    whose ids are redacted whatever the graph holds then; ``event_id``, the message it is for, so reading that again
    stores no second entry); the
    entries' keys. Those an earlier attempt of the same delete left are among them, whatever ``record_ids`` holds now,
    and an id they name is not stored again. Raises ``RedactionIntentError`` when one is not stored."""
    new = dict.fromkeys(r for r in record_ids if isinstance(r, str) and r)
    containers = dict.fromkeys(c for c in container_ids if isinstance(c, str) and c)
    keys: list[str] = []
    if not armed:
        async for key, entry in _entries_of(config_service, org_id, connector_id):
            earlier = entry.get("recordIds")
            # A confirmed one is due by itself, for a record's own delete.
            if isinstance(earlier, list) and entry.get("confirmed") is not True:
                keys.append(key)
                named = containers if entry.get("containers") is True else new
                for earlier_id in earlier:
                    named.pop(earlier_id, None)
    now = get_epoch_timestamp_in_ms()
    chunks = [
        (ids[i:i + CHUNK], kind)
        for ids, kind in ((list(new), {}), (list(containers), {"containers": True})) for i in range(0, len(ids), CHUNK)
    ]
    for chunk, kind in chunks:
        name = hashlib.sha256(event_id.encode()).hexdigest()[:32] if event_id else uuid4().hex
        key = f"{DIRECTORY}{org_id}/{connector_id}/{name}"
        entry = {"orgId": org_id, "connectorId": connector_id, "recordIds": chunk, "requestedAt": now, "armed": armed, **kind,
                 **({"confirmed": True} if confirmed else {})}
        # A store that failed raises: False says the key is there, which for an event is its own earlier entry.
        if not await config_service.create_config_if_absent(key, entry) and not event_id:
            raise RedactionIntentError("could not record the records whose conversation text the delete removes")
        keys.append(key)
    return keys


async def _keys_of(config_service: ConfigurationService, org_id: str, connector_id: str) -> list[str]:
    return sorted(await config_service.list_keys_in_directory(f"{DIRECTORY}{org_id}/{connector_id}/"))


async def _entries_of(
    config_service: ConfigurationService, org_id: str, connector_id: str,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """The connector's entries, read one at a time. What cannot be read is left out: a delete must not fail on what an
    earlier attempt left."""
    try:
        keys = await _keys_of(config_service, org_id, connector_id)
    except Exception:
        return
    for key in keys:
        try:
            entry = await config_service.get_config(key, use_cache=False, raise_on_error=True)
        except Exception:
            continue
        if isinstance(entry, dict):
            yield key, entry


async def settle_entry(
    config_service: ConfigurationService, graph: IGraphDBProvider, key: str, entry: dict[str, Any],
    transport: NodeTransport | None = None, *, dry_run: bool = False, purge_until: float | None = None,
) -> int:
    """Redact the entry's ids the graph no longer holds and purge their stored model results, until ``purge_until`` (loop
    time); an id not purged stays in the entry, and nothing raises for it. While its connector is still being deleted,
    the ids the graph still holds stay in the entry: a cascade that stopped part way can leave records a later listing no
    longer finds. Once the connector is gone or its delete was reverted, nothing is left to wait for, and the entry
    goes. How many records it redacted (would redact, with ``dry_run``, which changes nothing). Raises when the graph,
    Node or the store could not answer; the entry then stays for a retry (every step is idempotent)."""
    org_id = entry.get("orgId")
    ids = entry.get("recordIds")
    held: list[str] = []
    gone: list[str] = []
    unpurged: list[str] = []
    containers = entry.get("containers") is True
    gone_ids = gone_container_ids if containers else gone_record_ids
    if isinstance(org_id, str) and org_id and isinstance(ids, list):
        with for_org(org_id, job="conversation_redaction"):
            # A confirmed delete (a record delete given up on) redacts its ids whatever the graph holds now: an id pushed
            # again is a new life, and the text is the earlier one's, as the inline step redacts it.
            gone = (
                [i for i in dict.fromkeys(ids) if isinstance(i, str) and i] if entry.get("confirmed") is True
                else await gone_ids(graph, ids)
            )
            if dry_run:
                return len(gone)
            failure: Exception | None = None
            try:
                if gone:
                    await redact_record_text(config_service, org_id, gone, transport)
                gone_set = set(gone)
                held = [i for i in dict.fromkeys(ids) if isinstance(i, str) and i and i not in gone_set]
                if held:
                    app = await graph.get_document(
                        str(entry.get("connectorId") or ""), CollectionNames.APPS.value, raise_on_error=True,
                    )
                    if app is None:
                        # The connector is gone: a later cascade (a retry's, whose own intent may not name these ids) can
                        # have removed held records after the read above. Read them again before the entry goes.
                        late = await gone_ids(graph, held)
                        if late:
                            gone = [*gone, *late]
                            await redact_record_text(config_service, org_id, late, transport)
                        held = []
                    elif app.get("status") != _DELETING:
                        held = []
            except Exception as exc:
                failure = exc      # raised below: the purge does not need Node's redaction route
            # A confirmed delete's id may name a live record again, whose results stay: the graph is asked, and a failed read
            # raises before anything is purged. A container has no model results.
            if gone and not containers:
                erased = await gone_record_ids(graph, gone) if entry.get("confirmed") is True else gone
                if erased:
                    unpurged = await paid_results_cleanup.purge_paid_results(config_service, org_id, erased, until=purge_until)
            if failure is not None:
                raise failure
    if left := [*held, *unpurged]:
        # A store failure raises and the entry stays for a retry; one removed since it was read stays removed.
        await config_service.update_config(
            key, lambda current: {**current, "recordIds": left} if isinstance(current, dict) else NO_CHANGE,
            keep_in_cache=False,
        )
        return len(gone)
    if dry_run:
        return 0
    if not await delete_config_confirmed(config_service, key):
        raise RedactionIntentError("a settled redaction intent was not removed")
    return len(gone)


async def settle_after_delete(
    config_service: ConfigurationService, graph: IGraphDBProvider, logger: Logger, keys: Sequence[str], *,
    within_seconds: float | None = None, purge_seconds: float | None = None,
) -> None:
    """Arm the delete's entries once its cascade returned, then settle them (no new one after ``within_seconds``). All are
    armed before the first call to Node, which can take long, so a stop leaves none to wait a day. Never raises: an entry
    not settled stays, armed where that write went through, for the late-write sweep and the janitor task. The purges of
    all of them share ``purge_seconds``, for a caller somebody waits for; without it each entry's has its own limit."""
    def arm(current: Any) -> Any:  # noqa: ANN401
        return {**current, "armed": True} if isinstance(current, dict) else NO_CHANGE

    async def settle(key: str) -> None:
        entry = await config_service.get_config(key, use_cache=False, raise_on_error=True)
        if isinstance(entry, dict) and entry.get("armed") is True:
            await settle_entry(config_service, graph, key, entry, purge_until=purge_until)

    async def attempt(step: Awaitable[Any]) -> None:
        try:
            await step
        except Exception as exc:
            logger.warning("conversation_redaction.intent_left", extra={"error_type": type(exc).__name__})

    purge_until = None if purge_seconds is None else asyncio.get_running_loop().time() + purge_seconds
    for key in keys:
        await attempt(update_config_changed(config_service, key, arm, keep_in_cache=False))
    started = time.monotonic()
    for key in keys:
        if within_seconds is not None and time.monotonic() - started >= within_seconds:
            return
        await attempt(settle(key))


async def settle_left_entries(
    config_service: ConfigurationService, graph: IGraphDBProvider, logger: Logger, org_id: str, connector_id: str,
) -> None:
    """What the delete of a connector that is gone left, after a stop or an outage: none of it needs to wait. Raises when
    the store cannot list it."""
    keys = await _keys_of(config_service, org_id, connector_id)
    await settle_after_delete(config_service, graph, logger, keys, within_seconds=LEFT_SECONDS)


async def due_entries(
    config_service: ConfigurationService, *, now_ms: int, limit: int, org_id: str | None = None,
    after: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Up to ``limit`` entries to settle (one org's only, with ``org_id``), in key order after ``after``: armed ones,
    and unarmed ones a day old. Raises when the store cannot answer."""
    due: list[tuple[str, dict[str, Any]]] = []
    directory = DIRECTORY if org_id is None else f"{DIRECTORY}{org_id}/"
    for key in sorted(await config_service.list_keys_in_directory(directory)):
        if after is not None and key <= after:
            continue
        entry = await config_service.get_config(key, use_cache=False, raise_on_error=True)
        if not isinstance(entry, dict):
            continue
        requested = entry.get("requestedAt")
        stale = isinstance(requested, int) and now_ms - requested >= STALE_MS
        if entry.get("armed") is True or stale:
            due.append((key, entry))
            if len(due) >= limit:
                break
    return due


__all__ = [
    "DIRECTORY",
    "RedactionIntentError",
    "due_entries",
    "record_redaction_intent",
    "settle_after_delete",
    "settle_entry",
    "settle_left_entries",
]
