"""Writing commenters outside a record's sync: the processor's commenters-only write, and the paced backfill that gives
records stored before a connector wrote commenters theirs, then stamps the connector."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, EntityRelations, OriginTypes
from app.connectors.core.base.data_processor import (
    commenter_backfill as backfill_module,
)
from app.connectors.core.base.data_processor.commenter_backfill import (
    BACKFILL_PAGE_SIZE,
    SETTLED,
    CommenterBackfill,
    CommentersRead,
)
from app.connectors.core.base.data_processor.commenters import COMMENTER_COUNT_FIELD
from app.connectors.core.base.data_processor.record_people import (
    commenters_only,
    link_record_people,
)
from app.models.entities import (
    Commenter,
    Record,
    RecordType,
    SourcePerson,
    TicketRecord,
)

COMMENTED_BY = EntityRelations.COMMENTED_BY.value
LOG = logging.getLogger("test.commenter.writers")


def _ticket(connector: Connectors = Connectors.JIRA, **kw: object) -> TicketRecord:
    return TicketRecord(**{
        "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
        "origin": OriginTypes.CONNECTOR.value, "connector_name": connector, "connector_id": "conn-1",
        "version": 1, "record_type": RecordType.TICKET, "assignee_email": "ann@acme.com",
        "shared_with": [SourcePerson(email="bob@acme.com")], **kw,
    })


def _store() -> MagicMock:
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(side_effect=lambda emails, **_: {
        e: SimpleNamespace(id=f"u-{e[0]}") for e in emails})
    store.get_user_by_source_id = AsyncMock(side_effect=lambda sid, connector_id, **_: SimpleNamespace(id=f"u-{sid}"))
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.upsert_person_by_source_key = AsyncMock(return_value=None)
    store.replace_record_entity_relations = AsyncMock()
    store.batch_update_nodes = AsyncMock(return_value=True)
    store.is_transient_error = MagicMock(return_value=False)
    return store


async def test_a_commenters_only_write_keeps_every_other_person_edge_as_stored() -> None:
    store = _store()
    record = commenters_only(_ticket(), [Commenter(source_id="pat")], unlinked=2)
    await link_record_people(record, store, LOG)

    call = store.replace_record_entity_relations.await_args
    keep = set(call.kwargs["keep_edge_types"])
    assert keep == {e.value for e in EntityRelations} - {COMMENTED_BY}
    assert [e["edgeType"] for e in call.args[-1]] == [COMMENTED_BY]
    assert store.batch_update_nodes.await_args.args[0] == [{"id": "rec-1", COMMENTER_COUNT_FIELD: 3}]


def _processor(stamped: bool = False, pages: list[list[Record]] | None = None) -> MagicMock:
    processor = MagicMock()
    processor.commenters_backfilled = AsyncMock(return_value=stamped)
    processor.mark_commenters_backfilled = AsyncMock()
    processor.link_record_commenters = AsyncMock()
    remaining = list(pages or [])

    async def page(connector_id: str, status: object, limit: int | None = None, after_key: str | None = None) -> list:
        return remaining.pop(0) if remaining else []

    processor.get_records_by_status = AsyncMock(side_effect=page)
    return processor


def _rec(rid: str, kind: RecordType = RecordType.TICKET, **kw: object) -> Record:
    return Record(id=rid, org_id="org-1", record_name="r", record_type=kind, external_record_id=f"x-{rid}", version=1,
                  connector_id="conn-1", origin=OriginTypes.CONNECTOR, connector_name=Connectors.JIRA, **kw)


class _Cursor:
    def __init__(self, point: dict | None = None) -> None:
        self.point = point or {}
        self.saved: list[dict] = []

    async def load(self) -> dict:
        return self.point

    async def save(self, point: dict) -> None:
        self.point = point
        self.saved.append(point)


def _backfill(processor: MagicMock, read: AsyncMock, cursor: _Cursor, *, connector: Connectors = Connectors.JIRA,
              clock: object = None) -> CommenterBackfill:
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    backfill = CommenterBackfill(processor, "conn-1", connector, (RecordType.TICKET.value,), read, cursor.load,
                                 cursor.save, LOG, pause=pause, **({"clock": clock} if clock else {}))
    backfill.pauses = pauses  # type: ignore[attr-defined]
    return backfill


async def test_a_connector_with_nothing_stored_is_stamped_before_its_first_sync_with_no_source_call() -> None:
    processor, read, cursor = _processor(), AsyncMock(), _Cursor()
    assert await _backfill(processor, read, cursor).stamp_if_nothing_stored()
    processor.mark_commenters_backfilled.assert_awaited_once_with("conn-1")
    read.assert_not_awaited()


async def test_a_connector_with_records_stored_is_not_stamped_until_the_backfill_passes_them() -> None:
    processor, read, cursor = _processor(pages=[[_rec("a")]]), AsyncMock(), _Cursor()
    assert not await _backfill(processor, read, cursor).stamp_if_nothing_stored()
    processor.mark_commenters_backfilled.assert_not_awaited()


async def test_the_backfill_writes_each_record_read_then_stamps_the_connector() -> None:
    pages = [[_rec("a"), _rec("b"), _rec("f", RecordType.FILE)], [_rec("c")]]
    processor = _processor(pages=pages)
    read = AsyncMock(side_effect=lambda records: {
        r.id: (SETTLED if r.id == "b" else CommentersRead([Commenter(source_id="pat")], 1)) for r in records})
    cursor = _Cursor()
    backfill = _backfill(processor, read, cursor)
    run = await backfill.run()

    assert run.done and run.pages == 2 and run.written == 2
    written = [c.args[0].id for c in processor.link_record_commenters.await_args_list]
    assert written == ["a", "c"]
    assert processor.link_record_commenters.await_args_list[0].kwargs == {"unlinked": 1}
    assert [r.id for r in read.await_args_list[0].args[0]] == ["a", "b"]  # a file carries no comments
    processor.mark_commenters_backfilled.assert_awaited_once_with("conn-1")
    assert backfill.pauses == [backfill_module.BACKFILL_PAUSE_SECONDS] * 2
    assert processor.get_records_by_status.await_args_list[1].kwargs == {"limit": BACKFILL_PAGE_SIZE, "after_key": "f"}


async def test_a_record_left_unread_starts_the_pass_again_and_never_stamps() -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b")]])
    read = AsyncMock(return_value={"a": CommentersRead([], 0)})
    cursor = _Cursor()
    run = await _backfill(processor, read, cursor).run()

    assert run.restarted and not run.done and run.unread == 1
    processor.mark_commenters_backfilled.assert_not_awaited()
    assert cursor.point == {"afterKey": "", "missed": False}


async def test_a_run_stops_at_its_time_and_the_next_resumes_from_the_cursor() -> None:
    ticks = iter([0.0, 0.0, backfill_module.BACKFILL_RUN_SECONDS + 1])
    processor = _processor(pages=[[_rec("a")], [_rec("b")]])
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([], 0) for r in records})
    cursor = _Cursor()
    run = await _backfill(processor, read, cursor, clock=lambda: next(ticks)).run()
    assert not run.done and run.pages == 1 and cursor.point["afterKey"] == "a"

    await _backfill(processor, read, cursor).run()
    assert processor.get_records_by_status.await_args_list[-2].kwargs["after_key"] == "a"
    processor.mark_commenters_backfilled.assert_awaited_once()


async def test_a_failed_page_is_logged_and_the_pass_resumes_later() -> None:
    processor = _processor(pages=[[_rec("a")]])
    read = AsyncMock(side_effect=RuntimeError("source down"))
    run = await _backfill(processor, read, _Cursor()).run()
    assert not run.done and run.written == 0


async def test_a_stamped_connector_reads_nothing() -> None:
    processor, read = _processor(stamped=True, pages=[[_rec("a")]]), AsyncMock()
    assert (await _backfill(processor, read, _Cursor()).run()).done
    read.assert_not_awaited()
    processor.get_records_by_status.assert_not_awaited()


@pytest.mark.parametrize("method", ["run", "stamp_if_nothing_stored"])
async def test_a_connector_that_does_not_write_commenters_has_no_backfill(method: str) -> None:
    processor, read = _processor(pages=[[_rec("a")]]), AsyncMock()
    await getattr(_backfill(processor, read, _Cursor(), connector=Connectors.LINEAR), method)()
    processor.commenters_backfilled.assert_not_awaited()
    processor.mark_commenters_backfilled.assert_not_awaited()


async def test_the_processor_writes_commenters_only_for_a_commenter_writer() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    fake = MagicMock()
    fake.logger = LOG
    tx = _store()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=tx)
    transaction.__aexit__ = AsyncMock(return_value=None)
    fake._sync_transaction = MagicMock(return_value=transaction)

    await DataSourceEntitiesProcessor.link_record_commenters(fake, _ticket(Connectors.LINEAR), [Commenter(source_id="p")])
    fake._sync_transaction.assert_not_called()

    await DataSourceEntitiesProcessor.link_record_commenters(fake, _ticket(Connectors.JIRA), [Commenter(source_id="p")])
    assert [e["edgeType"] for e in tx.replace_record_entity_relations.await_args.args[-1]] == [COMMENTED_BY]
