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
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenter_backfill import (
    BACKFILL_PAGE_SIZE,
    SETTLED,
    CommenterBackfill,
    CommentersRead,
)
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTERS_PARTIAL_FIELD,
)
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
from tests.support.log_capture import assert_text_free, failure_line

COMMENTED_BY = EntityRelations.COMMENTED_BY.value
LOG = logging.getLogger("test.commenter.writers")


def _settling(graph: MagicMock) -> MagicMock:
    """A processor stand-in whose one transaction reads and writes through ``graph``."""
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=graph)
    transaction.__aexit__ = AsyncMock(return_value=None)
    fake = MagicMock()
    fake._sync_transaction = MagicMock(return_value=transaction)
    return fake


@pytest.fixture(autouse=True)
def jira_and_confluence_write(monkeypatch: pytest.MonkeyPatch) -> None:
    # The writers ship before the connectors join the list, so these cases name the writers themselves.
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA, Connectors.CONFLUENCE}))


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
    # Marked before the edges, then settled with the count: two people the text shows without a name have no edge.
    marked, settled = (c.args[0] for c in store.batch_update_nodes.await_args_list)
    assert marked == [{"id": "rec-1", COMMENTERS_PARTIAL_FIELD: True}]
    assert settled == [{"id": "rec-1", COMMENTER_COUNT_FIELD: 3, COMMENTERS_PARTIAL_FIELD: True}]


def _processor(stamped: bool = False, pages: list[list[Record]] | None = None, counted: set[str] | None = None) -> MagicMock:
    processor = MagicMock()
    processor.commenters_backfilled = AsyncMock(return_value=stamped)
    processor.mark_commenters_backfilled = AsyncMock()
    processor.link_record_commenters = AsyncMock()
    processor.records_with_commenter_count = AsyncMock(side_effect=lambda ids: {i for i in ids if i in (counted or set())})
    processor.settle_commenters_partial = AsyncMock()
    processor.mark_partial = AsyncMock()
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
              clock: object = None, read_chunk: int | None = None) -> CommenterBackfill:
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    backfill = CommenterBackfill(processor, "conn-1", connector, (RecordType.TICKET.value,), read, cursor.load,
                                 cursor.save, LOG, pause=pause, **({"clock": clock} if clock else {}),
                                 **({"read_chunk": read_chunk} if read_chunk else {}))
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
    assert cursor.point == backfill_module.BackfillCursor().to_point()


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


async def test_a_record_that_stores_a_count_is_not_read_again_and_one_without_is_whatever_its_revision() -> None:
    # "b" carries the newer revision with no count (written while its connector was not yet a writer): still owed.
    pages = [[_rec("a"), _rec("b", external_revision_id="1700000000000:abc")]]
    processor = _processor(pages=pages, counted={"a"})
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([], 0) for r in records})
    run = await _backfill(processor, read, _Cursor()).run()

    assert [r.id for r in read.await_args.args[0]] == ["b"]
    assert [c.args[0].id for c in processor.link_record_commenters.await_args_list] == ["b"]
    assert run.done and run.written == 1
    processor.mark_commenters_backfilled.assert_awaited_once_with("conn-1")


async def test_a_restarted_pass_reads_only_the_records_still_without_a_count() -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b"), _rec("c")]], counted={"a", "c"})
    read = AsyncMock(return_value={"b": CommentersRead([], 0)})
    await _backfill(processor, read, _Cursor({"afterKey": "", "missed": False})).run()
    assert [r.id for r in read.await_args.args[0]] == ["b"]


async def test_a_page_whose_every_record_has_a_count_makes_no_source_call() -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b")]], counted={"a", "b"})
    read = AsyncMock()
    assert (await _backfill(processor, read, _Cursor()).run()).done
    read.assert_not_awaited()


async def test_a_failed_count_read_stops_the_run_before_the_cursor_moves_and_stamps_nothing() -> None:
    processor = _processor(pages=[[_rec("a")]])
    processor.records_with_commenter_count = AsyncMock(side_effect=RuntimeError("graph down"))
    read, cursor = AsyncMock(), _Cursor()
    run = await _backfill(processor, read, cursor).run()
    assert not run.done and cursor.saved == []
    read.assert_not_awaited()
    processor.mark_commenters_backfilled.assert_not_awaited()


async def test_one_failed_write_is_logged_by_id_and_the_pass_moves_on_without_stamping(
    caplog: pytest.LogCaptureFixture,
) -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b")], [_rec("c")]])
    processor.link_record_commenters = AsyncMock(side_effect=[RuntimeError("secret text 123"), None, None])
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([Commenter(source_id="pat")]) for r in records})
    cursor = _Cursor()
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        run = await _backfill(processor, read, cursor).run()

    assert [c.args[0].id for c in processor.link_record_commenters.await_args_list] == ["a", "b", "c"]
    assert run.written == 2 and run.unread == 1 and run.restarted and not run.done
    processor.mark_commenters_backfilled.assert_not_awaited()
    assert cursor.point == backfill_module.BackfillCursor().to_point()  # the next run reads the pass again
    fields = failure_line(caplog.records, "commenter_backfill.record_not_written", "internal", logging.WARNING,
                          "secret text 123")
    assert fields["record_id"] == "a" and fields["connector_id"] == "conn-1"
    assert_text_free(caplog.records, "secret text 123")


async def test_a_cancelled_write_is_not_swallowed() -> None:
    import asyncio

    processor = _processor(pages=[[_rec("a")]])
    processor.link_record_commenters = AsyncMock(side_effect=asyncio.CancelledError())
    read = AsyncMock(return_value={"a": CommentersRead([], 0)})
    with pytest.raises(asyncio.CancelledError):
        await _backfill(processor, read, _Cursor()).run()


async def test_the_processor_names_the_records_that_store_a_count() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[
        {"_key": "a", COMMENTER_COUNT_FIELD: 0}, {"_key": "b", COMMENTER_COUNT_FIELD: None}, {"_key": "c"},
        {"id": "d", COMMENTER_COUNT_FIELD: 4}, {"_key": "e", COMMENTER_COUNT_FIELD: True},
    ])
    fake = MagicMock()
    fake.data_store_provider.graph_provider = graph
    assert await DataSourceEntitiesProcessor.records_with_commenter_count(fake, ["a", "b", "c", "d", "e"]) == {"a", "d"}
    assert graph.get_nodes_by_field_in.await_args.kwargs == {
        "return_fields": ["_key", COMMENTER_COUNT_FIELD], "raise_on_error": True}
    graph.get_nodes_by_field_in.reset_mock()
    assert await DataSourceEntitiesProcessor.records_with_commenter_count(fake, []) == set()
    graph.get_nodes_by_field_in.assert_not_awaited()


async def test_a_stamped_connector_reads_nothing() -> None:
    processor, read = _processor(stamped=True, pages=[[_rec("a")]]), AsyncMock()
    assert (await _backfill(processor, read, _Cursor()).run()).done
    read.assert_not_awaited()
    processor.get_records_by_status.assert_not_awaited()


@pytest.mark.parametrize("method", ["run", "stamp_if_nothing_stored"])
async def test_a_connector_that_does_not_write_commenters_has_no_backfill(method: str) -> None:
    processor, read = _processor(pages=[[_rec("a")]]), AsyncMock()
    await getattr(_backfill(processor, read, _Cursor(), connector=Connectors.ZENDESK), method)()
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

    await DataSourceEntitiesProcessor.link_record_commenters(fake, _ticket(Connectors.ZENDESK), [Commenter(source_id="p")])
    fake._sync_transaction.assert_not_called()

    await DataSourceEntitiesProcessor.link_record_commenters(fake, _ticket(Connectors.JIRA), [Commenter(source_id="p")])
    assert [e["edgeType"] for e in tx.replace_record_entity_relations.await_args.args[-1]] == [COMMENTED_BY]
    # The edges and the count are one transaction even where transactions are off by default.
    fake._sync_transaction.assert_called_once_with(explicit=True)
    # The mark before the edges, then the count with it, both in that transaction.
    assert [sorted(c.args[0][0]) for c in tx.batch_update_nodes.await_args_list] == [
        ["commentersPartial", "id"], ["commenterCount", "commentersPartial", "id"]]


class _Clock:
    """A clock the test's reader moves, so a test sets how long a chunk takes."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_a_slow_page_is_read_in_chunks_and_a_run_keeps_every_chunk_it_finished() -> None:
    """A page whose reads outlast the run's time stops between chunks, with the cursor at the last record handled:
    the next run starts there instead of reading the whole page again."""
    clock = _Clock()
    page = [_rec(k) for k in "abcde"]
    processor = _processor(pages=[page, page[2:]])

    async def slow(records: list[Record]) -> dict:
        clock.now += 200.0
        return {r.id: CommentersRead([Commenter(source_id=f"p-{r.id}")]) for r in records}

    read, cursor = AsyncMock(side_effect=slow), _Cursor()
    run = await _backfill(processor, read, cursor, clock=clock, read_chunk=1).run()

    assert [c.args[0] for c in read.await_args_list] == [[page[0]], [page[1]]]
    assert run.written == 2 and not run.done
    assert cursor.point == backfill_module.BackfillCursor(after_key="b").to_point()
    processor.mark_commenters_backfilled.assert_not_awaited()

    clock.now = 0.0
    run = await _backfill(processor, read, cursor, clock=clock, read_chunk=1).run()
    assert processor.get_records_by_status.await_args.kwargs["after_key"] == "b"
    assert [c.args[0][0].id for c in read.await_args_list[2:]] == ["c", "d"]


async def test_one_chunk_slower_than_the_whole_run_still_moves_the_cursor() -> None:
    clock = _Clock()
    processor = _processor(pages=[[_rec("a"), _rec("b")]])

    async def slower_than_a_run(records: list[Record]) -> dict:
        clock.now += 10_000.0
        return {r.id: CommentersRead([]) for r in records}

    cursor = _Cursor()
    run = await _backfill(processor, AsyncMock(side_effect=slower_than_a_run), cursor, clock=clock, read_chunk=1).run()
    assert run.written == 1 and cursor.point["afterKey"] == "a"


async def test_a_bulk_reader_keeps_one_read_per_page() -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b"), _rec("c")]])
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([]) for r in records})
    run = await _backfill(processor, read, _Cursor()).run()
    assert read.await_count == 1 and run.written == 3 and run.done


async def test_the_pass_settles_counted_records_from_the_store_and_marks_the_rest_before_reading_them() -> None:
    # Version 2: every record the pass meets ends with its mark set, so a stamp at 2 covers the marks too.
    assert commenters_module.COMMENTERS_BACKFILL_VERSION == 2
    order: list[str] = []
    processor = _processor(pages=[[_rec("a"), _rec("b"), _rec("c", RecordType.FILE)]], counted={"a"})
    processor.settle_commenters_partial = AsyncMock(side_effect=lambda ids: order.append(f"settle:{ids}"))
    processor.mark_partial = AsyncMock(side_effect=lambda ids, _role: order.append(f"mark:{ids}"))

    async def read(records: list[Record]) -> dict:
        order.append(f"read:{[r.id for r in records]}")
        return {r.id: CommentersRead([]) for r in records}

    assert (await _backfill(processor, AsyncMock(side_effect=read), _Cursor()).run()).done
    # The counted record is settled without a source call; the owed one is marked before it is read; a file is neither.
    assert order == ["settle:['a']", "mark:['b']", "read:['b']"]


async def test_a_record_the_reader_cannot_settle_stays_marked() -> None:
    processor = _processor(pages=[[_rec("a"), _rec("b")]])
    read = AsyncMock(return_value={"a": SETTLED})
    await _backfill(processor, read, _Cursor()).run()
    processor.mark_partial.assert_awaited_once_with(["a", "b"], EntityRelations.COMMENTED_BY)
    # Neither was written, so neither mark is cleared; b was left unread and the pass will start again.
    processor.link_record_commenters.assert_not_awaited()


async def test_the_processor_settles_a_counted_record_from_its_commenter_edges() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[
        {"_key": "whole", COMMENTER_COUNT_FIELD: 2}, {"_key": "capped", COMMENTER_COUNT_FIELD: 3},
        {"_key": "unread"}, {"_key": "flag", COMMENTER_COUNT_FIELD: True},
    ])
    edges = {
        "records/whole": [{"edgeType": COMMENTED_BY, "_to": "users/u-1"}, {"edgeType": COMMENTED_BY, "_to": "person/p-1"},
                          {"edgeType": "ASSIGNED_TO", "_to": "users/u-1"}],
        "records/capped": [{"edgeType": COMMENTED_BY, "_to": "users/u-1"}, {"edgeType": COMMENTED_BY, "_to": "users/u-2"}],
    }
    graph.get_edges_from_node = AsyncMock(side_effect=lambda node, _coll, **_: edges[node])
    graph.batch_update_nodes = AsyncMock(return_value=True)
    fake = _settling(graph)
    await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["whole", "capped", "unread", "flag"])
    assert graph.batch_update_nodes.await_args.args == (
        [{"id": "whole", COMMENTERS_PARTIAL_FIELD: False}, {"id": "capped", COMMENTERS_PARTIAL_FIELD: True}], "records")
    assert all(c.kwargs == {"raise_on_error": True} for c in graph.get_edges_from_node.await_args_list)


async def test_a_failed_edge_read_or_a_refused_mark_raises() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.exceptions.graph_db_exceptions import GraphWriteError

    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": "a", COMMENTER_COUNT_FIELD: 1}])
    graph.get_edges_from_node = AsyncMock(side_effect=RuntimeError("graph down"))
    with pytest.raises(RuntimeError):
        await DataSourceEntitiesProcessor.settle_commenters_partial(_settling(graph), ["a"])
    fake = MagicMock()
    fake.data_store_provider.graph_provider = graph
    graph.batch_update_nodes = AsyncMock(return_value=False)
    with pytest.raises(GraphWriteError):
        await DataSourceEntitiesProcessor.mark_partial(fake, ["a"], EntityRelations.COMMENTED_BY)


async def test_a_cursor_an_earlier_backfill_version_saved_starts_the_pass_again() -> None:
    # A pass interrupted before this version settled the marks: resuming after its key would leave the records before
    # it unsettled, then stamp the connector as if it had passed them.
    processor = _processor(pages=[[_rec("a"), _rec("b")]])
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([], 0) for r in records})
    cursor = _Cursor({"afterKey": "a", "missed": False})
    run = await _backfill(processor, read, cursor).run()
    assert run.done
    assert processor.get_records_by_status.await_args_list[0].kwargs["after_key"] is None
    assert [r.id for r in read.await_args.args[0]] == ["a", "b"]


async def test_a_cursor_this_version_saved_resumes_after_its_key() -> None:
    processor = _processor(pages=[[_rec("b")]])
    read = AsyncMock(side_effect=lambda records: {r.id: CommentersRead([], 0) for r in records})
    saved = backfill_module.BackfillCursor(after_key="a").to_point()
    await _backfill(processor, read, _Cursor(saved)).run()
    assert processor.get_records_by_status.await_args_list[0].kwargs["after_key"] == "a"


async def test_a_settled_mark_a_newer_commenters_write_changed_under_it_is_set_back_to_partial() -> None:
    # The settle reads the count and the edges, then writes: a commenters write that lands in between must not be
    # overwritten by a mark read before it. A lower bound said once too often is the safe side.
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(side_effect=[
        [{"_key": "a", COMMENTER_COUNT_FIELD: 1}],
        [{"_key": "a", COMMENTER_COUNT_FIELD: 2}],
    ])
    graph.get_edges_from_node = AsyncMock(return_value=[{"edgeType": COMMENTED_BY, "_to": "users/u-1"}])
    graph.batch_update_nodes = AsyncMock(return_value=True)
    fake = _settling(graph)
    await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["a"])
    assert graph.batch_update_nodes.await_args.args == ([{"id": "a", COMMENTERS_PARTIAL_FIELD: True}], "records")


async def test_a_settled_mark_nothing_changed_under_is_written_once() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": "a", COMMENTER_COUNT_FIELD: 1}])
    graph.get_edges_from_node = AsyncMock(return_value=[{"edgeType": COMMENTED_BY, "_to": "users/u-1"}])
    graph.batch_update_nodes = AsyncMock(return_value=True)
    fake = _settling(graph)
    await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["a"])
    graph.batch_update_nodes.assert_awaited_once_with([{"id": "a", COMMENTERS_PARTIAL_FIELD: False}], "records")


async def test_a_settled_mark_whose_second_read_fails_is_rolled_back_with_it() -> None:
    # The settle writes the mark false before the read that must confirm it. A concurrent write may have marked the
    # record partial in between; a second read that fails must not leave the false mark behind.
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    stored = {"a": True}
    reads = 0

    def view(buffered: list[dict] | None) -> MagicMock:
        async def nodes(*_a: object, **_k: object) -> list[dict]:
            nonlocal reads
            reads += 1
            if reads > 1:
                raise ConnectionError("graph down")
            return [{"_key": "a", COMMENTER_COUNT_FIELD: 1}]

        async def update(nodes_: list[dict], _coll: str) -> bool:
            for n in nodes_:
                if buffered is None:
                    stored[n["id"]] = n[COMMENTERS_PARTIAL_FIELD]
                else:
                    buffered.append(n)
            return True

        g = MagicMock()
        g.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
        g.get_edges_from_node = AsyncMock(return_value=[{"edgeType": COMMENTED_BY, "_to": "users/u-1"}])
        g.batch_update_nodes = AsyncMock(side_effect=update)
        return g

    pending: list[dict] = []

    async def leave(exc_type: object, *_a: object) -> None:
        if exc_type is None:
            for n in pending:
                stored[n["id"]] = n[COMMENTERS_PARTIAL_FIELD]

    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=view(pending))
    transaction.__aexit__ = AsyncMock(side_effect=leave)
    fake = MagicMock()
    fake.data_store_provider.graph_provider = view(None)
    fake._sync_transaction = MagicMock(return_value=transaction)
    with pytest.raises(ConnectionError):
        await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["a"])
    assert stored == {"a": True}
