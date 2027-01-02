"""Records whose content cannot be read now, for a reason that is not theirs.

The indexer fails a record for good when its source refuses it, unless the answer tells it to wait (``source_settling``).
A sign-in Salesforce refuses, a kind of record the connected account may not read and an outage say nothing about the
record asked for, and they pass. So that record waits in line, with the reason on it, and is asked for again by itself,
for a day at most. A person who opens it is told the same reason at once.

What failed all the same (after that day, or in an earlier version) goes back in line once a sync read its kind
(``queue_failed_again``): the reason a record failed with, and when it did (``freed_before``), say whether that can still
hold. Each costs Salesforce a few requests, so a sync takes back only some of them. A file that is broken, or that the
account may not open, stays failed.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Optional

from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.connectors.core.base.error.stream_errors import source_settling
from app.connectors.sources.salesforce.api_errors import (
    API_OFF,
    FIELD_REFUSED,
    NOT_SEEN,
    OBJECT_REFUSED,
    salesforce_error,
)
from app.connectors.sources.salesforce.sight import RECORD_KINDS, kind_of
from app.connectors.sources.salesforce.sync_notices import FILE_NOT_FOUND

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.connectors.sources.salesforce.session import SignIn
    from app.connectors.sources.salesforce.sight import LastSync, Sight
    from app.models.entities import Record, RecordType

# A right or a sign-in is put right by a person; the line to Salesforce comes back by itself.
_RIGHTS_WAIT_S = 3600
_OUTAGE_WAIT_S = 1800
# Thousands of records can wait for the same thing. The first one asked after this time asks Salesforce, the others are
# given its answer.
_TOLD_FOR_S = 360

_CONFLICT = HttpStatusCode.CONFLICT.value
_OUTAGES = (HttpStatusCode.BAD_GATEWAY.value, HttpStatusCode.GATEWAY_TIMEOUT.value)
_REFUSALS = (
    HttpStatusCode.FORBIDDEN.value, HttpStatusCode.NOT_FOUND.value, HttpStatusCode.UNPROCESSABLE_ENTITY.value,
)

# Words of the reasons stored on failed records: this connector's, those of stream_errors.py and of user_errors.py.
# No longer true once a sync read the record's kind.
PASSED = (
    "kept limiting how often PipesHub can read from it",
    "used up the API requests it may make",
    "has expired or been revoked",
    "could not renew it just now",
    "another Salesforce org",
    "is not connected",
    "is currently disabled",
    "may not use Salesforce's API",
)
# These can also be a record's own, so they count only for what failed before something changed (``freed_before``): the
# first ones are no longer true once Salesforce answers again, those after them once the connected account may read more, or
# is another one.
ONCE = (
    "could not be reached or did not respond",
    "Could not reach",
    "could not reach",
    "timed out",
    "did not answer in time",
    "Too many requests to",
    "is busy with other long requests",
    "Could not retrieve this item. Please try again",
    "does not show this item to the account",
    "may not read this kind of item",
    "does not let the connected user read this file",
    "did not find this file for the connected user",
    "no longer exists in",
    "cannot be downloaded from",
    "Access to this item was denied by",
)
# Longer than from one daily sync to the next. A record waits a day for Salesforce before it fails, and where syncs are this
# far apart, none of them may have met what it waited for.
_LONG_AGO_MS = 48 * 3600 * 1000
# So many failed records go back in line per sync.
AT_ONCE = 500


class RecordWaits:
    def __init__(self, new_account: Callable[[], Awaitable[bool]], clock: Callable[[], float] = time.monotonic) -> None:
        """``new_account``: whether the account signed in now is another than the last sync's. What it may not see is not
        known before the next one (sight.py)."""
        self._new_account = new_account
        self._clock = clock
        # By kind of record (None: every kind): the sign-in that was refused, until when that is told again, and the words.
        self._told: dict[Optional[RecordType], tuple[Optional[str], float, str]] = {}

    def raise_told(self, record: Record, token: Optional[str]) -> None:
        """The answer another record got a moment ago, where it holds for this one as well. Only for the indexer."""
        if not is_streaming_for_indexing():
            return
        for kind in (None, record.record_type):
            refused, until, reason = self._told.get(kind, (None, 0.0, ""))
            if reason and refused == token and self._clock() < until:
                raise source_settling(reason, retry_after_s=_RIGHTS_WAIT_S)

    @asynccontextmanager
    async def instead_of_failing(self, record: Record, token: Callable[[], Optional[str]]) -> AsyncIterator[None]:
        """Around one read of ``record``: what is raised in it is raised on, for the indexer as a wait where it is one.
        ``token``: the sign-in in use."""
        try:
            yield
        except HTTPException as e:
            if e.status_code == HttpStatusCode.NOT_FOUND.value and e.detail != FILE_NOT_FOUND:
                e.detail = NOT_SEEN  # a query that finds no row cannot tell a deleted record from a hidden one
            wait = await self._wait(e, record, token()) if is_streaming_for_indexing() else None
            if wait is None:
                raise
            raise wait from e

    async def _wait(self, refusal: HTTPException, record: Record, token: Optional[str]) -> Optional[HTTPException]:
        answer = salesforce_error(refusal)
        status, reason = refusal.status_code, str(refusal.detail)
        code = answer.error_code if answer else None
        all_refused = status == _CONFLICT or code in API_OFF
        if all_refused or code in (OBJECT_REFUSED, FIELD_REFUSED):
            self._told[None if all_refused else record.record_type] = (token, self._clock() + _TOLD_FOR_S, reason)
            return source_settling(reason, retry_after_s=_RIGHTS_WAIT_S)
        if status in _OUTAGES:
            return source_settling(reason, retry_after_s=_OUTAGE_WAIT_S)
        if status in _REFUSALS and await self._new_account():
            return source_settling(reason, retry_after_s=_RIGHTS_WAIT_S)
        return None


def freed_before(last: LastSync, sign_in: SignIn, sight: Sight) -> dict[str, int]:
    """By kind, the time (ms) up to which a record can have failed for something that has passed since, such as an outage or
    a missing right (``ONCE``). ``last``: the sync before this one. The first one after an update counts too: an earlier
    version let such records fail for good."""
    freed = dict(last.freed_before)
    for kind in sight.read & RECORD_KINDS.keys():
        if (
            kind not in last.seen or (kind in last.unseen and sight.whole(kind)) or last.by_another_than(sign_in)
            or last.ended_early or sight.now_ms - last.began_ms > _LONG_AGO_MS
        ):
            freed[kind] = sight.now_ms
    return freed


async def queue_failed_again(
    store: DataStoreProvider, processor: DataSourceEntitiesProcessor, connector_id: str, kinds: Collection[str],
    freed: Mapping[str, int], first_ms: int,
) -> None:
    """Put records of ``kinds`` that failed for a reason that has passed back in line for indexing, ``AT_ONCE`` at most; the
    next syncs take the others. ``freed``: see ``freed_before``. ``first_ms``: when this version first went through a sync."""
    def comes_back(record: Mapping[str, Any]) -> bool:
        kind, reason = kind_of(record), record.get("reason") or ""
        once = ONCE if _failed_at(record) <= freed.get(kind, -1) else ()
        return kind in kinds and not record.get("isDeleted") and any(words in reason for words in (*PASSED, *once))

    def turn(record: Mapping[str, Any]) -> tuple[int, int]:
        """What an earlier version left can be many, so it comes last, and of that first what changed last. Of the others what
        failed longest ago, so that one that fails each time holds up none."""
        if _failed_at(record) <= first_ms:
            return 1, -(record.get("sourceLastModifiedTimestamp") or 0)
        return 0, _failed_at(record)

    async with store.transaction() as tx_store:
        failed = await tx_store.get_nodes_by_filters(
            CollectionNames.RECORDS.value, {"connectorId": connector_id, "indexingStatus": ProgressStatus.FAILED.value},
            return_fields=["_key", "recordType", "isDeleted", "reason", "failedAt", "sourceLastModifiedTimestamp"],
            raise_on_error=True,
        )
    ids = [str(record["_key"]) for record in sorted(filter(comes_back, failed or ()), key=turn)[:AT_ONCE]]
    if ids:
        records = await processor.get_typed_records_by_ids(ids, raise_on_error=True)
        await processor.queue_waiting_records(list(records.values()), connector_id, refusals=(*PASSED, *ONCE))


def _failed_at(record: Mapping[str, Any]) -> int:
    """0 where it is not stored, as by older versions."""
    return record.get("failedAt") or 0
