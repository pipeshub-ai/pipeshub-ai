"""``commentersPartial`` as ``link_record_people`` writes it and the backfill settles it: true when a writer creates a
record that shows comments, true before a commenters write replaces the edges, then settled with the count; left as stored by a write that
did not read commenters. Partial means a commenter the source named has no edge: another org's member is nobody here."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityRelations,
    OriginTypes,
)
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTERS_PARTIAL_FIELD,
    MAX_COMMENTERS_PER_RECORD,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.models.entities import Commenter, Record, RecordType, TicketRecord
from app.schema.node_validator import SchemaValidationError

COMMENTED_BY = EntityRelations.COMMENTED_BY.value
LOG = logging.getLogger("test.commenters.partial")
BASE = {
    "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
    "origin": OriginTypes.CONNECTOR.value, "connector_name": Connectors.JIRA, "connector_id": "conn-1",
    "version": 1, "source_created_at": 1000, "source_updated_at": 2000, "record_type": RecordType.TICKET,
}
MEMBERS = {f"src-{i}": f"u-{i}" for i in range(80)}


def _store(events: list[str] | None = None) -> MagicMock:
    log = events if events is not None else []
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(side_effect=lambda emails, **_: {
        e: SimpleNamespace(id="u-ann", org_id="org-1") for e in emails if e == "ann@acme.com"})

    async def by_source(sid: str, connector_id: str, **_: object) -> object:
        if sid == "src-elsewhere":
            return SimpleNamespace(id="u-other", org_id="org-2")
        return SimpleNamespace(id=MEMBERS[sid], org_id="org-1") if sid in MEMBERS else None

    store.get_user_by_source_id = AsyncMock(side_effect=by_source)
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.upsert_person_by_source_key = AsyncMock(return_value=None)

    async def replace(*args: object, **kwargs: object) -> None:
        log.append("edges")

    async def update(nodes: list[dict], collection: str) -> bool:
        log.append(f"update:{sorted(k for k in nodes[0] if k != 'id')}")
        return True

    store.replace_record_entity_relations = AsyncMock(side_effect=replace)
    store.batch_update_nodes = AsyncMock(side_effect=update)
    store.is_transient_error = MagicMock(return_value=False)
    return store


@pytest.fixture(autouse=True)
def writes_jira(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA}))


def _ticket(commenters: list[Commenter] | None, **kw: object) -> TicketRecord:
    return TicketRecord(commenters=commenters, **{**BASE, **kw})


def _marks(store: MagicMock) -> list[bool]:
    calls = store.batch_update_nodes.await_args_list
    assert all(c.args[1] == CollectionNames.RECORDS.value for c in calls)
    return [n[COMMENTERS_PARTIAL_FIELD] for c in calls for n in c.args[0] if COMMENTERS_PARTIAL_FIELD in n]


def _settled(store: MagicMock) -> dict:
    (last,) = store.batch_update_nodes.await_args_list[-1].args[0]
    return last


async def test_a_writer_creating_a_record_that_shows_comments_marks_it() -> None:
    store = _store()
    await link_record_people(_ticket(None), store, LOG, may_have_edges=False)
    assert _marks(store) == [True]


async def test_a_create_of_a_record_that_shows_no_comments_or_of_another_source_marks_nothing() -> None:
    store = _store()
    file = Record(**{**BASE, "record_type": RecordType.FILE})
    await link_record_people(file, store, LOG, may_have_edges=False)
    await link_record_people(_ticket(None, connector_name=Connectors.ZENDESK), store, LOG, may_have_edges=False)
    assert _marks(store) == []


async def test_an_update_that_did_not_read_commenters_leaves_the_mark_alone() -> None:
    store = _store()
    await link_record_people(_ticket(None), store, LOG)
    await link_record_people(_ticket([Commenter(source_id="src-1")], people_unknown=[COMMENTED_BY]), store, LOG)
    store.batch_update_nodes.assert_not_awaited()


async def test_the_mark_is_set_before_the_edges_and_settled_with_the_count() -> None:
    events: list[str] = []
    store = _store(events)
    await link_record_people(_ticket([Commenter(source_id="src-1"), Commenter(source_id="src-2")]), store, LOG)
    assert events == [f"update:['{COMMENTERS_PARTIAL_FIELD}']", "edges",
                      f"update:{sorted([COMMENTER_COUNT_FIELD, COMMENTERS_PARTIAL_FIELD])}"]
    assert _settled(store) == {"id": "rec-1", COMMENTER_COUNT_FIELD: 2, COMMENTERS_PARTIAL_FIELD: False}


async def test_a_created_record_written_with_its_commenters_is_settled_too() -> None:
    store = _store()
    await link_record_people(_ticket([]), store, LOG, may_have_edges=False)
    assert _marks(store) == [True, False]


async def test_past_the_cap_the_record_is_partial() -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id=f"src-{i}") for i in range(MAX_COMMENTERS_PER_RECORD + 1)]),
                             store, LOG)
    assert _settled(store)[COMMENTERS_PARTIAL_FIELD] is True


async def test_a_commenter_shown_without_a_name_makes_it_partial() -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-1")], commenters_unlinked=1), store, LOG)
    assert _settled(store)[COMMENTERS_PARTIAL_FIELD] is True


async def test_a_person_that_could_not_be_written_makes_it_partial() -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-1"), Commenter(source_id="not-a-member")]), store, LOG)
    assert _settled(store) == {"id": "rec-1", COMMENTER_COUNT_FIELD: 2, COMMENTERS_PARTIAL_FIELD: True}


async def test_another_orgs_member_is_counted_and_leaves_nothing_out() -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-1"), Commenter(source_id="src-elsewhere")]), store, LOG)
    # The count still says two identities were read; no person of this org lacks an edge.
    assert _settled(store) == {"id": "rec-1", COMMENTER_COUNT_FIELD: 2, COMMENTERS_PARTIAL_FIELD: False}


async def test_an_app_and_another_orgs_member_never_set_the_mark_only_a_person_left_without_an_edge_does() -> None:
    app = Commenter(source_id="src-bot", email="bot@acme.com", is_service_account=True)
    elsewhere = Commenter(source_id="src-elsewhere")
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-1"), app, elsewhere]), store, LOG)
    assert _settled(store)[COMMENTERS_PARTIAL_FIELD] is False
    # An app alone, even many of them past the cap, is nobody.
    store = _store()
    await link_record_people(_ticket([Commenter(source_id=f"src-bot-{i}", is_service_account=True)
                                      for i in range(MAX_COMMENTERS_PER_RECORD + 1)]), store, LOG)
    assert _settled(store) == {"id": "rec-1", COMMENTER_COUNT_FIELD: 0, COMMENTERS_PARTIAL_FIELD: False}
    # A person shown with neither an id nor an email is a person of the source without an edge.
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-1"), app, elsewhere, Commenter()]), store, LOG)
    assert _settled(store)[COMMENTERS_PARTIAL_FIELD] is True


async def test_an_edge_the_store_refused_makes_it_partial() -> None:
    store = _store()
    store.replace_record_entity_relations = AsyncMock(side_effect=[SchemaValidationError("records", "schema"), None])
    await link_record_people(_ticket([Commenter(source_id="src-1")], assignee_email="ann@acme.com"), store, LOG)
    assert _settled(store)[COMMENTERS_PARTIAL_FIELD] is True


async def test_a_failed_count_write_leaves_the_record_marked_never_whole() -> None:
    store = _store()
    written: list[dict] = []

    async def update(nodes: list[dict], collection: str) -> bool:
        if COMMENTER_COUNT_FIELD in nodes[0]:
            raise ConnectionError("store went away")
        written.extend(nodes)
        return True

    store.batch_update_nodes = AsyncMock(side_effect=update)
    store.is_transient_error = MagicMock(return_value=True)
    with pytest.raises(ConnectionError):
        await link_record_people(_ticket([Commenter(source_id="src-1")]), store, LOG)
    # Where the store committed the mark and the edges on their own, the record still reads as partial.
    assert written == [{"id": "rec-1", COMMENTERS_PARTIAL_FIELD: True}]
    store.replace_record_entity_relations.assert_awaited_once()


class _Graph:
    """One store both the writer and the backfill's settlement read and write: the record's node and its edges."""

    def __init__(self) -> None:
        self.node: dict = {"_key": "rec-1"}
        self.edges: list[dict] = []

    async def replace_record_entity_relations(self, _rid: str, _collections: object, _origin: object,
                                              edges: list[dict], **_: object) -> None:
        self.edges = list(edges)

    async def batch_update_nodes(self, nodes: list[dict], _collection: str) -> bool:
        for node in nodes:
            self.node.update({k: v for k, v in node.items() if k != "id"})
        return True

    async def get_nodes_by_field_in(self, *_: object, **__: object) -> list[dict]:
        return [dict(self.node)]

    async def get_edges_from_node(self, *_: object, **__: object) -> list[dict]:
        return list(self.edges)


@pytest.mark.parametrize("commenters, unlinked", [
    ([Commenter(source_id="src-1"), Commenter()], 0),
    ([Commenter(source_id="src-1"), Commenter(), Commenter()], 0),
    ([Commenter(source_id="src-1")], 1),
    ([Commenter(source_id="src-1"), Commenter(source_id="not-a-member")], 0),
    ([Commenter(source_id=f"src-{i}") for i in range(MAX_COMMENTERS_PER_RECORD + 1)], 0),
], ids=["shown_without_id_or_email", "two_shown_without_id_or_email", "counted_unlinked", "not_written", "past_cap"])
async def test_a_record_written_partial_stays_partial_when_the_backfill_settles_it(
    commenters: list[Commenter], unlinked: int,
) -> None:
    # The settlement reads only the stored count and edges, so whatever made the write partial must show in the count:
    # an unknown commenter must never read as complete there.
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = _Graph()
    store = _store()
    store.replace_record_entity_relations = AsyncMock(side_effect=graph.replace_record_entity_relations)
    store.batch_update_nodes = AsyncMock(side_effect=graph.batch_update_nodes)
    await link_record_people(_ticket(commenters, commenters_unlinked=unlinked), store, LOG)
    assert graph.node[COMMENTERS_PARTIAL_FIELD] is True
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=graph)
    transaction.__aexit__ = AsyncMock(return_value=None)
    fake = MagicMock()
    fake._sync_transaction = MagicMock(return_value=transaction)
    await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["rec-1"])
    assert graph.node[COMMENTERS_PARTIAL_FIELD] is True
    assert graph.node[COMMENTER_COUNT_FIELD] > len(graph.edges)


async def test_a_record_whose_commenters_are_all_linked_is_settled_whole() -> None:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

    graph = _Graph()
    store = _store()
    store.replace_record_entity_relations = AsyncMock(side_effect=graph.replace_record_entity_relations)
    store.batch_update_nodes = AsyncMock(side_effect=graph.batch_update_nodes)
    app = Commenter(source_id="src-bot", is_service_account=True)
    await link_record_people(_ticket([Commenter(source_id="src-1"), Commenter(source_id="src-2"), app]), store, LOG)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=graph)
    transaction.__aexit__ = AsyncMock(return_value=None)
    fake = MagicMock()
    fake._sync_transaction = MagicMock(return_value=transaction)
    await DataSourceEntitiesProcessor.settle_commenters_partial(fake, ["rec-1"])
    assert graph.node == {"_key": "rec-1", COMMENTER_COUNT_FIELD: 2, COMMENTERS_PARTIAL_FIELD: False}
