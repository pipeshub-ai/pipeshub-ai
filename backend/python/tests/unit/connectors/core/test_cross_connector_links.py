"""Records joined across connectors by the web address or issue key one of them names: the save path's part.

A save writes, in its own transaction, the references the record makes and the link keys it can be found at; the
``LINKED_TO`` edges they give are written after the commit (``LinkRunner``), whichever record was saved first. These
tests pin that wiring on the processor with a stub store; the joins themselves are proved in every interleaving by
``links/test_link_interleavings.py`` and on each store by the integration suites.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    RecordRelations,
)
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.link_phase2 import LinkRunner, LinkWork
from app.models.entities import (
    FileRecord,
    MessageRecord,
    RecordType,
    RelatedExternalRecord,
    WebpageRecord,
)
from tests.support.log_capture import failure_line

JIRA = "https://acme.atlassian.net/browse/PA-1718"
PAGE = "https://acme.atlassian.net/wiki/spaces/ENG/pages/4242/Release+plan"


class _Store:
    """A data store whose transaction yields ``tx`` and records whether it committed."""

    def __init__(self, tx: AsyncMock) -> None:
        self.tx = tx
        self.graph_provider = MagicMock()
        self.committed = False

    @contextlib.asynccontextmanager
    async def transaction(self, **_options: object) -> Any:  # noqa: ANN401
        yield self.tx
        self.committed = True


class _Runner:
    """Stands in for ``LinkRunner``: records each run and whether the store had committed by then."""

    runs: list[tuple[LinkWork, str, bool]] = []
    store: _Store | None = None

    def __init__(self, provider: object, logger: object) -> None:
        pass

    async def run(self, work: LinkWork, *, trigger: str, connector_id: str | None = None) -> None:
        _Runner.runs.append((work, trigger, _Runner.store.committed))


def _tx() -> AsyncMock:
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=None)
    tx.get_record_group_by_external_id = AsyncMock(return_value=None)
    tx.delete_edges_by_relationship_types = AsyncMock(return_value=0)
    tx.batch_upsert_node_relations = AsyncMock()
    tx.batch_upsert_records = AsyncMock()
    tx.replace_record_refs = AsyncMock(side_effect=lambda org, rows, token, now: [r["id"] for r in rows])
    tx.attach_link_keys = AsyncMock(return_value={"keys": ["k1"], "holders": []})
    return tx


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[DataSourceEntitiesProcessor, _Store]:
    store = _Store(_tx())
    proc = DataSourceEntitiesProcessor(MagicMock(), store, AsyncMock())
    proc.org_id = "org-1"
    proc.messaging_producer = AsyncMock()
    _Runner.runs = []
    _Runner.store = store
    monkeypatch.setattr(processor_module, "LinkRunner", _Runner)
    return proc, store


def _message(related: list[RelatedExternalRecord] | None) -> MessageRecord:
    rec = MessageRecord(
        org_id="org-1", record_name="eng", record_type=RecordType.MESSAGE, external_record_id="burst_C1",
        version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE, connector_id="slack",
        mime_type=MimeTypes.BLOCKS.value, weburl="https://acme.slack.com/archives/C1/p1",
        related_external_records=related,
    )
    rec.id = "msg-1"
    return rec


def _file() -> FileRecord:
    rec = FileRecord(
        org_id="org-1", record_name="plan", record_type=RecordType.FILE, external_record_id="f1", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id="drive",
        mime_type="text/html", weburl=PAGE, is_file=True,
        related_external_records=[RelatedExternalRecord(external_record_id=JIRA, record_type=RecordType.WEBPAGE,
                                                        weburl=JIRA)],
    )
    rec.id = "file-1"
    return rec


def _by_address(*urls: str) -> list[RelatedExternalRecord]:
    return [RelatedExternalRecord(external_record_id=u, record_type=RecordType.WEBPAGE, weburl=u) for u in urls]


async def _save(proc: DataSourceEntitiesProcessor, record: object) -> None:
    async with proc._sync_transaction() as tx:
        await proc._process_record(record, [], tx)


async def test_a_pasted_address_is_stored_as_a_reference_and_joined_after_the_commit(world: tuple) -> None:
    proc, store = world

    await _save(proc, _message(_by_address(JIRA + "?focusedCommentId=1")))

    rows = store.tx.replace_record_refs.await_args.args[1]
    assert [r["id"] for r in rows] == ["msg-1"]
    assert [(ref["relation"], ref["matchedBy"]) for ref in rows[0]["refs"]] == [
        (RecordRelations.LINKED_TO.value, "url")]
    # No lookup, no placeholder and no edge in the save itself.
    assert {r.id for c in store.tx.batch_upsert_records.await_args_list for r in c.args[0]} == {"msg-1"}
    store.tx.batch_upsert_node_relations.assert_not_awaited()
    [(work, trigger, committed)] = _Runner.runs
    assert committed
    assert trigger == "save"
    assert ("org-1", "msg-1") in work.holders
    assert ("org-1", "k1") in work.keys


def _page(connector: Connectors, **related: object) -> WebpageRecord:
    rec = WebpageRecord(
        org_id="org-1", record_name="Release plan", record_type=RecordType.CONFLUENCE_PAGE, external_record_id="4242",
        version=1, origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="wiki",
        mime_type=MimeTypes.BLOCKS.value, weburl=PAGE, **related,
    )
    rec.id = "page-1"
    return rec


async def test_a_page_naming_an_issue_is_stored_as_a_reference_like_a_ticket(world: tuple) -> None:
    proc, store = world
    by_key = RelatedExternalRecord(external_record_id="PA-1718", record_type=RecordType.TICKET,
                                   relation_type=RecordRelations.LINKED_TO, issue_key="PA-1718")

    await _save(proc, _page(Connectors.CONFLUENCE, related_external_records=[by_key, *_by_address(JIRA)]))

    [row] = store.tx.replace_record_refs.await_args.args[1]
    assert row["id"] == "page-1"
    assert sorted(ref["matchedBy"] for ref in row["refs"]) == ["key", "url"]
    # Named by key or address: never a placeholder, joined after the commit.
    assert {r.id for c in store.tx.batch_upsert_records.await_args_list for r in c.args[0]} == {"page-1"}
    [(work, _trigger, committed)] = _Runner.runs
    assert committed
    assert ("org-1", "page-1") in work.holders


async def test_a_page_whose_links_were_not_read_keeps_the_stored_ones(world: tuple) -> None:
    proc, store = world

    page = _page(Connectors.WEB)
    assert page.related_external_records is None
    await _save(proc, page)

    store.tx.replace_record_refs.assert_not_awaited()
    store.tx.delete_edges_by_relationship_types.assert_not_awaited()
    [row] = store.tx.attach_link_keys.await_args.args[1]
    assert row["id"] == "page-1"


async def test_a_rolled_back_save_owes_no_link_work(world: tuple) -> None:
    proc, _store = world

    with pytest.raises(RuntimeError):
        async with proc._sync_transaction() as tx:
            await proc._process_record(_message(_by_address(JIRA)), [], tx)
            raise RuntimeError

    assert _Runner.runs == []


async def test_a_record_that_does_not_read_links_is_still_found_at_its_address(world: tuple) -> None:
    proc, store = world

    await _save(proc, _file())

    store.tx.replace_record_refs.assert_not_awaited()
    [row] = store.tx.attach_link_keys.await_args.args[1]
    assert row["id"] == "file-1"
    assert row["keys"]


async def test_dropping_the_connectors_own_edges_keeps_the_address_matched_ones(world: tuple) -> None:
    proc, store = world

    await _save(proc, _message([]))

    kwargs = store.tx.delete_edges_by_relationship_types.await_args.kwargs
    assert kwargs["keep_address_matched"] is True
    assert kwargs["collection"] == CollectionNames.NODE_RELATIONS.value


async def test_a_nested_save_runs_its_link_work_once_the_outermost_transaction_committed(world: tuple) -> None:
    proc, _store = world

    async with proc._sync_transaction() as tx:
        async with proc._sync_transaction() as inner:
            await proc._process_record(_message(_by_address(JIRA)), [], inner)
        assert _Runner.runs == []
        await proc._process_record(_file(), [], tx)

    [(work, _trigger, committed)] = _Runner.runs
    assert committed
    assert ("org-1", "msg-1") in work.holders


async def test_phase_two_never_fails_the_save_that_owes_it(caplog: pytest.LogCaptureFixture) -> None:
    provider = MagicMock()
    provider.materialise_links = AsyncMock(side_effect=RuntimeError("store down"))
    work = LinkWork()
    work.add_holders("org-1", ["msg-1"], "t")

    with caplog.at_level(logging.DEBUG, logger="link-phase2-test"):
        await LinkRunner(provider, logging.getLogger("link-phase2-test")).run(work, trigger="save")

    failure_line(caplog.records, "link_phase2.deferred", "internal", logging.ERROR, "store down", handler="run")
