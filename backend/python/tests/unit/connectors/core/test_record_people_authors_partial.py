"""``authorsPartial``, written on one path (``link_record_people``), for chat records only: true when a chat record is
created without its authors, true before an authors write replaces the edges, then whether a human writer of this org
got no edge; left as stored by a write that did not read the authors. An app and another org's member never set it."""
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
from app.connectors.core.base.data_processor import record_people
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    _BatchLookups,
)
from app.connectors.core.base.data_processor.partial_marks import (
    AUTHORS_PARTIAL_FIELD,
    PARTIAL_MARK_OF,
)
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.models.entities import MailRecord, MessageRecord, RecordType, SourcePerson
from app.schema.node_validator import SchemaValidationError

LOG = logging.getLogger("test.authors.partial")
BASE = {
    "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
    "origin": OriginTypes.CONNECTOR.value, "connector_name": Connectors.SLACK_WORKSPACE, "connector_id": "conn-1",
    "version": 1, "source_created_at": 1000, "source_updated_at": 2000, "record_type": RecordType.MESSAGE,
}
MEMBERS = {f"U{i}": f"u-{i}" for i in range(260)}


def _store(events: list[str] | None = None) -> MagicMock:
    log = events if events is not None else []
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(return_value={})

    async def by_source(sid: str, connector_id: str, **_: object) -> object:
        if sid == "U-elsewhere":
            return SimpleNamespace(id="u-other", org_id="org-2")
        return SimpleNamespace(id=MEMBERS[sid], org_id="org-1") if sid in MEMBERS else None

    store.get_user_by_source_id = AsyncMock(side_effect=by_source)
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.upsert_person_by_source_key = AsyncMock(return_value="p-new")
    store.upsert_person_by_email = AsyncMock(return_value="p-mail")

    async def replace(*args: object, **kwargs: object) -> frozenset[str]:
        log.append("edges")
        return frozenset()

    async def update(nodes: list[dict], collection: str) -> bool:
        log.append(f"mark:{nodes[0].get(AUTHORS_PARTIAL_FIELD)}" if AUTHORS_PARTIAL_FIELD in nodes[0] else "update")
        return True

    store.replace_record_entity_relations = AsyncMock(side_effect=replace)
    store.batch_update_nodes = AsyncMock(side_effect=update)
    store.is_transient_error = MagicMock(return_value=False)
    return store


def _writer(uid: str | None, *, app: bool = False, email: str | None = None) -> SourcePerson:
    return SourcePerson(source_id=uid, email=email, display_name=uid, is_service_account=app)


def _burst(authors: list[SourcePerson] | None, **kw: object) -> MessageRecord:
    return MessageRecord(authors=authors, **{**BASE, **kw})


def _marks(store: MagicMock) -> list[bool]:
    calls = store.batch_update_nodes.await_args_list
    assert all(c.args[1] == CollectionNames.RECORDS.value for c in calls)
    return [n[AUTHORS_PARTIAL_FIELD] for c in calls for n in c.args[0] if AUTHORS_PARTIAL_FIELD in n]


def _author_edges(store: MagicMock) -> list[str]:
    edges = store.replace_record_entity_relations.await_args_list[-1].args[3]
    return [e["_to"] for e in edges if e["edgeType"] == EntityRelations.AUTHORED_BY.value]


def test_the_author_role_is_marked_through_the_one_table() -> None:
    assert PARTIAL_MARK_OF[EntityRelations.AUTHORED_BY.value] == AUTHORS_PARTIAL_FIELD


async def test_every_writer_linked_is_exact() -> None:
    store = _store()
    await link_record_people(_burst([_writer("U1"), _writer("U2")]), store, LOG)
    assert _author_edges(store) == ["users/u-1", "users/u-2"]
    assert _marks(store) == [True, False]


async def test_the_mark_is_written_true_before_the_edges_change_and_settled_after() -> None:
    events: list[str] = []
    await link_record_people(_burst([_writer("U1")]), _store(events), LOG)
    assert events == ["mark:True", "edges", "mark:False"]


async def test_a_chat_record_created_with_its_authors_is_settled_in_one_write() -> None:
    events: list[str] = []
    await link_record_people(_burst([_writer("U1")]), _store(events), LOG, may_have_edges=False)
    # Absent reads as true until the write after the edges.
    assert events == ["edges", "mark:False"]


async def test_an_app_only_burst_is_exact() -> None:
    store = _store()
    await link_record_people(_burst([_writer("B1", app=True), _writer("USLACKBOT", app=True)]), store, LOG,
                             may_have_edges=False)
    assert _marks(store) == [False]


async def test_another_orgs_member_never_sets_it() -> None:
    store = _store()
    await link_record_people(_burst([_writer("U1"), _writer("U-elsewhere")]), store, LOG)
    assert _author_edges(store) == ["users/u-1"]
    assert _marks(store) == [True, False]


async def test_a_writer_shown_without_an_id_or_an_email_leaves_it_partial() -> None:
    store = _store()
    await link_record_people(_burst([_writer("U1"), _writer(None)]), store, LOG)
    assert _marks(store) == [True, True]


async def test_a_writer_whose_person_node_failed_leaves_it_partial() -> None:
    store = _store()
    store.upsert_person_by_source_key = AsyncMock(side_effect=RuntimeError("write failed"))
    await link_record_people(_burst([_writer("U1"), _writer("U-outsider")]), store, LOG)
    assert _author_edges(store) == ["users/u-1"]
    assert _marks(store) == [True, True]


async def test_a_writer_whose_person_went_before_the_edges_were_written_leaves_it_partial() -> None:
    """The store saves the record without a link to a person removed since the look-up and says so: the mark is settled
    from the edges written, not the ones asked for."""
    store = _store()
    store.replace_record_entity_relations = AsyncMock(return_value=frozenset({"person/p-new"}))
    await link_record_people(_burst([_writer("U1"), _writer("U-outsider")]), store, LOG)
    assert "person/p-new" in _author_edges(store)
    assert _marks(store) == [True, True]


async def test_a_store_that_does_not_say_what_it_wrote_leaves_it_partial() -> None:
    store = _store()
    store.replace_record_entity_relations = AsyncMock(return_value=None)
    await link_record_people(_burst([_writer("U1")]), store, LOG)
    assert _marks(store) == [True, True]


async def test_a_held_write_is_sent_before_the_mark_and_a_person_it_missed_leaves_it_partial() -> None:
    """Where the store holds entity-relation writes back to send a slice's together (``defers_writes``), the writer sends
    this record's before it settles the mark, and reads what the store could not link."""
    events: list[str] = []
    inner = _store(events)
    inner.graph_provider = SimpleNamespace(defers_writes=True)

    async def replace_many(held: dict[str, list[dict]], *_: object, **__: object) -> dict[str, frozenset[str]]:
        events.append("edges")
        return {"rec-1": frozenset({"person/p-new"})}

    inner.replace_records_entity_relations = AsyncMock(side_effect=replace_many)
    held = _BatchLookups(inner)
    await link_record_people(_burst([_writer("U1"), _writer("U-outsider")]), held, LOG)
    inner.replace_record_entity_relations.assert_not_awaited()
    assert events == ["mark:True", "edges", "mark:True"]
    await link_record_people(_burst([_writer("U1")], id="rec-2"), held, LOG)
    assert events[-2:] == ["edges", "mark:False"]


async def test_a_burst_past_the_cap_leaves_it_partial() -> None:
    store = _store()
    writers = [_writer(f"U{i}") for i in range(record_people.MAX_LINKED_PEOPLE + 5)]
    await link_record_people(_burst(writers), store, LOG)
    assert len(_author_edges(store)) == record_people.MAX_LINKED_PEOPLE
    assert _marks(store) == [True, True]


async def test_an_author_edge_the_store_refuses_leaves_it_partial() -> None:
    store = _store()
    calls = {"n": 0}

    async def replace(record_id: str, collections: list[str], origin: str, edges: list[dict], **_: object) -> frozenset[str]:
        calls["n"] += 1
        if calls["n"] == 1 and any(e["edgeType"] == EntityRelations.AUTHORED_BY.value for e in edges):
            raise SchemaValidationError("entityRelations", "edge type not in schema")
        return frozenset()

    store.replace_record_entity_relations = AsyncMock(side_effect=replace)
    record = _burst([_writer("U1")], involved_user_source_ids=["U1"])
    await link_record_people(record, store, LOG)
    assert _marks(store)[-1] is True


async def test_a_chat_record_created_without_its_authors_is_marked() -> None:
    store = _store()
    await link_record_people(_burst(None), store, LOG, may_have_edges=False)
    assert _marks(store) == [True]


async def test_an_update_that_did_not_read_the_authors_leaves_the_mark_alone() -> None:
    store = _store()
    await link_record_people(_burst(None), store, LOG)
    assert _marks(store) == []


async def test_a_failed_settle_leaves_the_mark_written_before_the_edges() -> None:
    events: list[str] = []
    store = _store(events)

    async def update(nodes: list[dict], collection: str) -> bool:
        if nodes[0].get(AUTHORS_PARTIAL_FIELD) is False:
            raise ConnectionError("store went away")
        events.append(f"mark:{nodes[0].get(AUTHORS_PARTIAL_FIELD)}")
        return True

    store.batch_update_nodes = AsyncMock(side_effect=update)
    with pytest.raises(ConnectionError):
        await link_record_people(_burst([_writer("U1")]), store, LOG)
    assert events == ["mark:True", "edges"]


async def test_another_connectors_chat_record_and_other_records_never_carry_it() -> None:
    store = _store()
    await link_record_people(_burst([_writer("U1")], connector_name=Connectors.GOOGLE_MAIL), store, LOG)
    mail = MailRecord(**{**BASE, "record_type": RecordType.MAIL, "connector_name": Connectors.GOOGLE_MAIL},
                      from_email="ann@acme.com")
    await link_record_people(mail, store, LOG)
    assert _marks(store) == []
