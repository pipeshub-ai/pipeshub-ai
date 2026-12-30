"""Records waiting for an unfinished record with the same content take its result only while both still hold that content.

The store reads who waits, then writes them. A record can be replaced between the two, and the one they wait for can be
indexed again after its caller read it. Run against a real store by the test modules beside this one.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.core.org_context import for_org
from app.models.entities import Record, RecordType
from app.modules.indexing.connector_off_events import (
    begin_run_revision,
    indexed_checksum_fields,
    note_run_checksum,
)
from app.services.graph_db.common.record_visibility import is_searchable_record

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
COMPLETED = ProgressStatus.COMPLETED.value
LOG = logging.getLogger("waiting-copies")
LOCK_WAIT_S = 10.0


class World:
    """``is_waited_on`` says whether a session waits for a lock of the given transaction; None where the store refuses such a write."""

    def __init__(self, provider: IGraphDBProvider, is_waited_on: Callable[[str], Awaitable[bool]] | None) -> None:
        self.provider = provider
        self.is_waited_on = is_waited_on
        self.org = uuid.uuid4().hex[:24]
        self.made: list[str] = []

    async def record(self, md5: str, status: ProgressStatus, **fields: object) -> str:
        key = uuid.uuid4().hex
        record = Record(
            id=key, org_id=self.org, record_name="file", record_type=RecordType.FILE, external_record_id=key,
            version=1, origin="CONNECTOR", connector_name=Connectors.GOOGLE_DRIVE, connector_id=f"{self.org}-drive",
            mime_type="text/plain", md5_hash=md5,
        )
        await self.provider.batch_upsert_nodes(
            [{**record.to_arango_base_record(), "indexingStatus": status.value, **fields}], RECORDS
        )
        self.made.append(key)
        return key

    async def stored(self, key: str) -> dict[str, Any]:
        return await self.provider.get_document(key, RECORDS, raise_on_error=True)

    async def finish(self, key: str, vrid: str) -> int:
        with for_org(self.org, job="waiting-copies-test"):
            return await self.provider.update_queued_duplicates_status(key, COMPLETED, vrid, run_md5=(await self.stored(key))["md5Checksum"])

    async def until_met(self, write: asyncio.Task[int], transaction: str) -> None:
        """Returns once ``write`` has met what ``transaction`` holds: it waits for it, or the store has refused it."""
        async with asyncio.timeout(LOCK_WAIT_S):
            if self.is_waited_on is None:
                await asyncio.wait([write])
                return
            while not await self.is_waited_on(transaction):
                assert not write.done(), "the write ended without waiting for the copy"
                await asyncio.sleep(0.05)

    async def clean_up(self) -> None:
        if self.made:
            await self.provider.delete_nodes(self.made, RECORDS)


async def a_waiting_copy_takes_the_result(world: World) -> None:
    waiting = await world.record("same", ProgressStatus.QUEUED)
    finished = await world.record("same", ProgressStatus.COMPLETED, virtualRecordId="v1")

    assert await world.finish(finished, "v1") == 1

    stored = await world.stored(waiting)
    assert is_searchable_record(stored)
    assert stored["virtualRecordId"] == "v1"


async def a_copy_replaced_before_the_write_keeps_waiting(world: World) -> None:
    waiting = await world.record("same", ProgressStatus.QUEUED)
    finished = await world.record("same", ProgressStatus.COMPLETED, virtualRecordId="v1")
    promote = world.provider._promote_queued_copies

    async def meanwhile(*args: object, **kwargs: object) -> int:
        assert await world.provider.update_node(waiting, RECORDS, {"md5Checksum": "new"})
        return await promote(*args, **kwargs)

    with patch.object(world.provider, "_promote_queued_copies", meanwhile):
        assert await world.finish(finished, "v1") == 0

    assert not is_searchable_record(await world.stored(waiting))


async def a_copy_being_replaced_while_the_write_waits_for_it_keeps_waiting(world: World) -> None:
    """The replacement holds the copy, uncommitted, when the write reaches it: the write must judge what it commits."""
    waiting = await world.record("same", ProgressStatus.QUEUED)
    finished = await world.record("same", ProgressStatus.COMPLETED, virtualRecordId="v1")
    promote = world.provider._promote_queued_copies
    promoting: list[asyncio.Task[int]] = []
    met = False

    async def meanwhile(*args: object, **kwargs: object) -> int:
        nonlocal met
        replacing = await world.provider.begin_transaction(read=[RECORDS], write=[RECORDS], explicit=True)
        try:
            assert await world.provider.update_node(waiting, RECORDS, {"md5Checksum": "new"}, transaction=replacing)
            promoting.append(asyncio.create_task(promote(*args, **kwargs)))
            await world.until_met(promoting[0], replacing)
            met = True
        finally:
            await world.provider.commit_transaction(replacing)
            if promoting:
                await asyncio.wait(promoting)
        return await promoting[0]

    with patch.object(world.provider, "_promote_queued_copies", meanwhile):
        promoted = await world.finish(finished, "v1")

    assert met, "the write never met the replacement"      # asserted here: the provider answers -1 for whatever is raised inside it
    # -1 where the store refuses a write that meets another one instead of letting it wait (ArangoDB)
    assert promoted == 0 or (promoted == -1 and world.is_waited_on is None)
    stored = await world.stored(waiting)
    assert not is_searchable_record(stored)
    assert stored["md5Checksum"] == "new"


async def a_record_indexed_again_hands_over_no_older_result(world: World) -> None:
    """The copy waits for the new content; the caller still holds the virtual record of the old one."""
    waiting = await world.record("new", ProgressStatus.QUEUED)
    for status, vrid in ((ProgressStatus.IN_PROGRESS, "v1"), (ProgressStatus.COMPLETED, "v2")):
        again = await world.record("new", status, virtualRecordId=vrid)

        assert await world.finish(again, "v1") == 0, status

        assert not is_searchable_record(await world.stored(waiting)), status


def _completing_fields(key: str, md5: str) -> dict[str, Any]:
    """What a run that indexed bytes with this checksum writes beside COMPLETED."""
    def run() -> dict[str, Any]:
        begin_run_revision({"_key": key})
        note_run_checksum(key, md5)
        return {"indexingStatus": COMPLETED, **indexed_checksum_fields(key)}

    return contextvars.copy_context().run(run)


async def a_record_replaced_while_it_was_indexed_hands_over_only_the_content_it_indexed(world: World) -> None:
    """The replacement is saved during the run: the checksum and the status change, the virtual record stays."""
    of_the_old = await world.record("old", ProgressStatus.QUEUED)
    of_the_new = await world.record("new", ProgressStatus.QUEUED)
    record = await world.record("old", ProgressStatus.IN_PROGRESS, virtualRecordId="v1")
    saved = {"md5Checksum": "new", "indexingStatus": ProgressStatus.NOT_STARTED.value}
    assert await world.provider.update_node(record, RECORDS, saved)
    assert await world.provider.update_node(record, RECORDS, _completing_fields(record, "old"))

    assert await world.finish(record, "v1") == 1

    assert not is_searchable_record(await world.stored(of_the_new))
    assert is_searchable_record(await world.stored(of_the_old))


async def a_failed_run_of_older_content_fails_no_copy_of_the_newer(world: World) -> None:
    """The replacement is saved during the run, and the run then fails."""
    waiting = await world.record("new", ProgressStatus.QUEUED)
    record = await world.record("new", ProgressStatus.FAILED, virtualRecordId="v1")

    with for_org(world.org, job="waiting-copies-test"):
        def fail(run_md5: str) -> Awaitable[int]:
            return world.provider.update_queued_duplicates_status(record, ProgressStatus.FAILED.value, "v1", run_md5=run_md5)

        assert await fail("old") == 0
        assert (await world.stored(waiting))["indexingStatus"] == ProgressStatus.QUEUED.value
        assert await fail("new") == 1
    assert (await world.stored(waiting))["indexingStatus"] == ProgressStatus.FAILED.value


CASES = (
    a_waiting_copy_takes_the_result,
    a_copy_replaced_before_the_write_keeps_waiting,
    a_copy_being_replaced_while_the_write_waits_for_it_keeps_waiting,
    a_record_indexed_again_hands_over_no_older_result,
    a_record_replaced_while_it_was_indexed_hands_over_only_the_content_it_indexed,
    a_failed_run_of_older_content_fails_no_copy_of_the_newer,
)


def case_id(case: Any) -> str:  # noqa: ANN401
    return case.__name__
