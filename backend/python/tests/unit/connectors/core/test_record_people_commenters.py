"""Commenter edges and the record's commenterCount: written only for a connector in ``COMMENTER_WRITERS``, kept as stored
when the connector did not read them, and counted so that the count equals the edges exactly when every commenter read
is linked."""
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
from app.connectors.core.base.data_processor import record_people
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTER_WRITERS,
    MAX_COMMENTERS_PER_RECORD,
)
from app.connectors.core.base.data_processor.record_people import (
    _NEW_EDGE_TYPES,
    link_record_people,
)
from app.models.entities import Commenter, RecordType, SourcePerson, TicketRecord
from app.schema.node_validator import SchemaValidationError
from app.utils.error_class import classify_error
from tests.support.log_capture import assert_text_free, failure_line

COMMENTED_BY = EntityRelations.COMMENTED_BY.value
BASE = {
    "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
    "origin": OriginTypes.CONNECTOR.value, "connector_name": Connectors.JIRA, "connector_id": "conn-1",
    "version": 1, "source_created_at": 1000, "source_updated_at": 2000, "record_type": RecordType.TICKET,
}
MEMBERS = {"ann@acme.com": "u-ann", "bob@acme.com": "u-bob"}
SOURCE_MEMBERS = {"src-ann": "u-ann", "src-ann-2": "u-ann", "src-bob": "u-bob", **{f"src-{i}": f"u-{i}" for i in range(80)}}


def _store() -> MagicMock:
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(
        side_effect=lambda emails, **_: {e: SimpleNamespace(id=MEMBERS[e]) for e in emails if e in MEMBERS},
    )
    store.get_user_by_source_id = AsyncMock(
        side_effect=lambda sid, connector_id, **_: SimpleNamespace(id=SOURCE_MEMBERS[sid]) if sid in SOURCE_MEMBERS else None,
    )
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.upsert_person_by_source_key = AsyncMock(return_value=None)
    store.replace_record_entity_relations = AsyncMock()
    store.batch_update_nodes = AsyncMock(return_value=True)
    store.is_transient_error = MagicMock(return_value=False)
    return store


@pytest.fixture
def writes_jira(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA}))


def _ticket(commenters: list[Commenter] | None, **kw: object) -> TicketRecord:
    return TicketRecord(commenters=commenters, **{**BASE, **kw})


def _commenter_edges(store: MagicMock) -> list[dict]:
    return [e for call in store.replace_record_entity_relations.await_args_list for e in call.args[-1]
            if e["edgeType"] == COMMENTED_BY]


def _count(store: MagicMock) -> int | None:
    writes = [n for call in store.batch_update_nodes.await_args_list for n in call.args[0]
              if COMMENTER_COUNT_FIELD in n]
    assert all(call.args[1] == CollectionNames.RECORDS.value for call in store.batch_update_nodes.await_args_list)
    return writes[-1][COMMENTER_COUNT_FIELD] if writes else None


def _keep(store: MagicMock) -> list[str]:
    return list(store.replace_record_entity_relations.await_args.kwargs["keep_edge_types"])


def test_jira_cloud_confluence_cloud_and_linear_write_commenters() -> None:
    # Each joins in its own reviewed change; Data Center and the personal connectors are not approved yet.
    assert COMMENTER_WRITERS == frozenset({Connectors.JIRA, Connectors.CONFLUENCE, Connectors.LINEAR})


def test_commented_by_is_a_new_edge_type() -> None:
    # An older pod's ArangoDB schema rejects it: logged, never a failed sync.
    assert COMMENTED_BY in _NEW_EDGE_TYPES


async def test_a_connector_that_does_not_write_commenters_keeps_the_stored_edges_and_count() -> None:
    store = _store()
    record = _ticket([Commenter(source_id="src-ann")], connector_name=Connectors.ZENDESK)
    await link_record_people(record, store, logging.getLogger("t"))
    assert COMMENTED_BY in _keep(store)
    assert _commenter_edges(store) == []
    store.batch_update_nodes.assert_not_awaited()


async def test_commenters_not_read_keep_the_stored_edges_and_count(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket(None), store, logging.getLogger("t"))
    assert COMMENTED_BY in _keep(store)
    store.batch_update_nodes.assert_not_awaited()


async def test_a_commenter_type_the_connector_could_not_tell_keeps_them_too(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-ann")], people_unknown=[COMMENTED_BY]), store,
                             logging.getLogger("t"))
    assert COMMENTED_BY in _keep(store) and _commenter_edges(store) == []
    store.batch_update_nodes.assert_not_awaited()


async def test_repeated_commenters_and_bots_are_one_edge_each_and_counted_once(writes_jira: None) -> None:
    store = _store()
    record = _ticket([
        Commenter(source_id="src-ann", last_commented_at=10), Commenter(source_id="src-ann", last_commented_at=30),
        Commenter(source_id="src-bob", last_commented_at=20), Commenter(source_id="bot-1", is_service_account=True),
    ])
    await link_record_people(record, store, logging.getLogger("t"))
    edges = _commenter_edges(store)
    assert sorted((e["_to"], e["sourceTimestamp"]) for e in edges) == [("users/u-ann", 30), ("users/u-bob", 20)]
    assert _count(store) == 2
    assert COMMENTED_BY not in _keep(store)


async def test_two_accounts_of_one_person_are_one_commenter(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-ann"), Commenter(source_id="src-ann-2")]), store,
                             logging.getLogger("t"))
    assert [e["_to"] for e in _commenter_edges(store)] == ["users/u-ann"]
    assert _count(store) == 1


async def test_past_the_cap_the_count_says_how_many_more_there_are(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id=f"src-{i}") for i in range(60)]), store,
                             logging.getLogger("t"))
    edges = _commenter_edges(store)
    assert len(edges) == MAX_COMMENTERS_PER_RECORD
    # In the order of their first comment, so a new comment does not change which ones are kept.
    assert [e["_to"] for e in edges] == [f"users/u-{i}" for i in range(MAX_COMMENTERS_PER_RECORD)]
    assert _count(store) == 60


async def test_a_commenter_who_cannot_be_linked_is_counted_and_not_linked(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-ann"), Commenter(source_id="nobody-known")]), store,
                             logging.getLogger("t"))
    assert [e["_to"] for e in _commenter_edges(store)] == ["users/u-ann"]
    assert _count(store) == 2


async def test_commenters_the_text_does_not_name_are_counted(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([Commenter(source_id="src-ann")], commenters_unlinked=2), store,
                             logging.getLogger("t"))
    assert _count(store) == 3


async def test_nobody_commented_clears_the_edges_and_counts_zero(writes_jira: None) -> None:
    store = _store()
    await link_record_people(_ticket([]), store, logging.getLogger("t"), may_have_edges=False)
    assert COMMENTED_BY not in _keep(store)
    assert _commenter_edges(store) == []
    assert _count(store) == 0


async def test_commenters_come_after_the_named_roles_and_before_the_sharees(writes_jira: None) -> None:
    record = _ticket([Commenter(source_id="src-bob")], assignee_email="ann@acme.com",
                     shared_with=[SourcePerson(email="ann@acme.com")])
    order = [link.edge_type for link in record_people.person_links(record)]
    assert order.index(EntityRelations.COMMENTED_BY) > order.index(EntityRelations.ASSIGNED_TO)
    assert order.index(EntityRelations.COMMENTED_BY) < order.index(EntityRelations.SHARED_WITH)


async def test_a_store_that_refuses_the_new_type_leaves_the_count_unknown_never_too_low(writes_jira: None) -> None:
    store = _store()
    store.replace_record_entity_relations = AsyncMock(side_effect=[SchemaValidationError("records", "schema"), None])
    await link_record_people(_ticket([Commenter(source_id="src-ann")], assignee_email="bob@acme.com"), store,
                             logging.getLogger("t"))
    # The retry drops the commenter edge; the count still says one commenter was read, so a missing edge stays unknown.
    refused, retried = store.replace_record_entity_relations.await_args_list
    assert [e["edgeType"] for e in refused.args[-1]] == ["ASSIGNED_TO", COMMENTED_BY]
    assert [e["edgeType"] for e in retried.args[-1]] == ["ASSIGNED_TO"]
    assert _count(store) == 1


async def test_a_store_that_refuses_the_count_logs_it_and_keeps_the_edges(writes_jira: None,
                                                                          caplog: pytest.LogCaptureFixture) -> None:
    store = _store()

    async def refuse(*_args: object) -> None:
        raise SchemaValidationError("records", "schema")

    store.batch_update_nodes = AsyncMock(side_effect=refuse)
    with caplog.at_level(logging.WARNING):
        await link_record_people(_ticket([Commenter(source_id="src-ann")]), store, logging.getLogger("t"))
    assert [e["_to"] for e in _commenter_edges(store)] == ["users/u-ann"]
    # The mark before the edges and the count after them are each refused, and each logged once.
    for event in ("record_people.partial_mark_not_written", "record_people.commenter_count_not_written"):
        fields = failure_line(caplog.records, event, classify_error(SchemaValidationError("records", "schema")),
                              logging.WARNING)
        assert fields["record_id"] == "rec-1"
    assert_text_free(caplog.records, "Schema validation failed")


async def test_a_failed_count_write_that_is_not_a_refusal_fails_the_record(writes_jira: None) -> None:
    store = _store()
    store.batch_update_nodes = AsyncMock(side_effect=TypeError("bad call"))
    with pytest.raises(TypeError):
        await link_record_people(_ticket([Commenter(source_id="src-ann")]), store, logging.getLogger("t"))
