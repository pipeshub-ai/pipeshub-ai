"""Record -> member edges: who a record names, resolved to
existing users only, written idempotently, never bcc."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, EntityRelations, OriginTypes
from app.connectors.core.base.data_processor import record_people
from app.connectors.core.base.data_processor.record_people import (
    _NEW_EDGE_TYPES,
    link_record_people,
    person_links,
    stored_people,
)
from app.connectors.sources.slack.common.people import message_authors
from app.models.entities import (
    CommentRecord,
    DealRecord,
    FileRecord,
    MailRecord,
    MessageRecord,
    Person,
    ProjectRecord,
    PullRequestRecord,
    RecordType,
    SourcePerson,
    TicketRecord,
)

BASE = {
    "id": "rec-1", "org_id": "org-1", "external_record_id": "ext-1", "record_name": "r",
    "origin": OriginTypes.CONNECTOR.value, "connector_name": Connectors.GOOGLE_MAIL, "connector_id": "conn-1",
    "version": 1, "source_created_at": 1000, "source_updated_at": 2000,
}
MEMBERS = {"ann@acme.com": "u-ann", "bob@acme.com": "u-bob", "cat@acme.com": "u-cat"}
SOURCE_MEMBERS = {"src-ann": "u-ann", "src-dan": "u-dan"}


def _store() -> MagicMock:
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(
        side_effect=lambda emails, **_: {e: SimpleNamespace(id=MEMBERS[e]) for e in emails if e in MEMBERS},
    )
    store.get_user_by_source_id = AsyncMock(
        side_effect=lambda sid, connector_id, **_: SimpleNamespace(id=SOURCE_MEMBERS[sid]) if sid in SOURCE_MEMBERS else None,
    )
    store.replace_record_entity_relations = AsyncMock()
    # A chat record's authorsPartial is written beside its author edges.
    store.batch_update_nodes = AsyncMock(return_value=True)
    return store


def _written(store: MagicMock) -> list[dict]:
    """Every edge written, across the record's write batches."""
    return [
        e for call in store.replace_record_entity_relations.await_args_list
        for e in call.args[-1]
    ]


def _edges(store: MagicMock) -> set[tuple[str, str]]:
    return {(e["_to"], e["edgeType"]) for e in _written(store)}


def _mail(**kw: object) -> MailRecord:
    return MailRecord(record_type=RecordType.MAIL, **{**BASE, **kw})


class TestMail:
    async def test_sender_to_and_cc_members_are_linked_and_bcc_never(self) -> None:
        store = _store()
        mail = _mail(
            from_email="Ann Lee <Ann@Acme.com>", to_emails=["bob@acme.com", "stranger@else.com"],
            cc_emails=["cat@acme.com"], bcc_emails=["bob@acme.com", "cat@acme.com"],
        )
        written = await link_record_people(mail, store, logging.getLogger("t"))
        assert _edges(store) == {
            ("users/u-ann", "AUTHORED_BY"), ("users/u-bob", "ADDRESSED_TO"), ("users/u-cat", "ADDRESSED_TO"),
        }
        assert written == 3
        assert all(e["sourceTimestamp"] == 1000 for e in _written(store))
        assert all((e["origin"], e["source"]) == ("INFERRED", "conn-1") for e in _written(store))

    async def test_a_recipient_who_is_not_a_member_gets_no_edge_and_no_node(self) -> None:
        store = _store()
        await link_record_people(_mail(to_emails=["stranger@else.com"]), store, logging.getLogger("t"))
        assert _written(store) == []
        assert not any(name.startswith("upsert") for name, *_ in store.method_calls)

    async def test_a_recipient_named_twice_is_one_edge(self) -> None:
        store = _store()
        await link_record_people(
            _mail(from_email="ann@acme.com", to_emails=["bob@acme.com"], cc_emails=["Bob <bob@acme.com>"]),
            store, logging.getLogger("t"),
        )
        assert sorted(_edges(store)) == [("users/u-ann", "AUTHORED_BY"), ("users/u-bob", "ADDRESSED_TO")]
        store.get_users_by_emails.assert_awaited_once()
        assert store.get_users_by_emails.await_args.args[0] == ["ann@acme.com", "bob@acme.com"]


class TestOneLookupPerRecord:
    async def test_a_mail_to_many_addresses_makes_one_lookup(self) -> None:
        store = _store()
        mail = _mail(from_email="ann@acme.com", to_emails=[f"x{i}@else.com" for i in range(40)], cc_emails=["Bob@Acme.com"])
        await link_record_people(mail, store, logging.getLogger("t"))
        store.get_users_by_emails.assert_awaited_once()
        assert len(store.get_users_by_emails.await_args.args[0]) == 42
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY"), ("users/u-bob", "ADDRESSED_TO")}


class TestOtherRecordTypes:
    def test_ticket_with_hidden_emails_links_by_source_id(self) -> None:
        ticket = TicketRecord(
            record_type=RecordType.TICKET, is_email_hidden=True, assignee_source_id=["src-ann"],
            reporter_source_id="src-dan", assignee_email="12345", **BASE,
        )
        links = person_links(ticket)
        assert {(link.edge_type, link.source_id) for link in links} == {
            (EntityRelations.ASSIGNED_TO, "src-ann"), (EntityRelations.REPORTED_BY, "src-dan"),
        }
        assert all(link.email is None for link in links)

    async def test_pull_request_named_by_source_id_links_by_it(self) -> None:
        """A source that shows no emails names a PR's people by account id; the email lists are then not read."""
        store = _store()
        pr = PullRequestRecord(
            record_type=RecordType.PULL_REQUEST, review_email=["cat@acme.com"],
            author_person=SourcePerson(source_id="src-ann", display_name="ann"),
            assignee_people=[SourcePerson(source_id="src-dan")],
            reviewer_people=[SourcePerson(source_id="src-ann"), SourcePerson(source_id="bot", is_service_account=True)],
            **BASE,
        )
        await link_record_people(pr, store, logging.getLogger("t"))
        assert _edges(store) == {
            ("users/u-ann", "CREATED_BY"), ("users/u-dan", "ASSIGNED_TO"), ("users/u-ann", "REVIEWED_BY"),
        }

    def test_a_rebuilt_record_keeps_the_roles_its_stored_fields_name_nobody_in(self) -> None:
        """The person fields are not stored on the node: a ticket rebuilt from storage rewrites the roles its stored
        emails name and keeps the edges of every other role (its author, its last editor)."""
        ticket = TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE)
        rebuilt, unrebuilt = stored_people(ticket)
        assert EntityRelations.ASSIGNED_TO.value not in rebuilt.people_unknown
        assert {EntityRelations.AUTHORED_BY.value, EntityRelations.LAST_MODIFIED_BY.value} <= set(rebuilt.people_unknown)
        assert unrebuilt == []

    def test_a_pull_request_role_with_names_but_no_emails_is_not_rebuilt(self) -> None:
        pr = PullRequestRecord(
            record_type=RecordType.PULL_REQUEST, creator_name="ann", creator_email="ann@acme.com",
            assignee=["dan", "eve"], assignee_email=["eve@acme.com"], review_name=["cat"], **BASE,
        )
        rebuilt, unrebuilt = stored_people(pr)
        assert unrebuilt == [EntityRelations.ASSIGNED_TO.value, EntityRelations.REVIEWED_BY.value]
        assert {EntityRelations.ASSIGNED_TO.value, EntityRelations.REVIEWED_BY.value} <= set(rebuilt.people_unknown)
        assert EntityRelations.CREATED_BY.value not in rebuilt.people_unknown

    async def test_ticket_and_project_keep_their_edges(self) -> None:
        store = _store()
        ticket = TicketRecord(
            record_type=RecordType.TICKET, assignee_email="ann@acme.com", creator_email="bob@acme.com",
            reporter_email="cat@acme.com", assignee_source_timestamp=5, **BASE,
        )
        await link_record_people(ticket, store, logging.getLogger("t"))
        edges = _written(store)
        assert {(e["_to"], e["edgeType"]) for e in edges} == {
            ("users/u-ann", "ASSIGNED_TO"), ("users/u-bob", "CREATED_BY"), ("users/u-cat", "REPORTED_BY"),
        }
        assert next(e for e in edges if e["edgeType"] == "ASSIGNED_TO")["sourceTimestamp"] == 5

        store = _store()
        await link_record_people(
            ProjectRecord(record_type=RecordType.PROJECT, lead_email="bob@acme.com", **BASE), store, logging.getLogger("t"),
        )
        assert _edges(store) == {("users/u-bob", "LEAD_BY")}

    async def test_comment_pull_request_and_deal(self) -> None:
        store = _store()
        await link_record_people(
            CommentRecord(record_type=RecordType.COMMENT, author_source_id="src-ann", **BASE), store, logging.getLogger("t"),
        )
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

        store = _store()
        await link_record_people(
            PullRequestRecord(
                record_type=RecordType.PULL_REQUEST, creator_email="ann@acme.com",
                assignee_email=["bob@acme.com"], review_email=["cat@acme.com"], **BASE,
            ),
            store, logging.getLogger("t"),
        )
        assert _edges(store) == {
            ("users/u-ann", "CREATED_BY"), ("users/u-bob", "ASSIGNED_TO"), ("users/u-cat", "REVIEWED_BY"),
        }

        store = _store()
        await link_record_people(DealRecord(record_type=RecordType.DEAL, owner_id="src-dan", **BASE), store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-dan", "OWNED_BY")}


class TestWriteBehaviour:
    async def test_existing_person_edges_are_replaced_in_one_call_and_only_those(self) -> None:
        """Edges to organisations belong to record_organizations: the call names
        only the member and person collections, INFERRED, and carries the new edges."""
        store = _store()
        ticket = TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE)
        await link_record_people(ticket, store, logging.getLogger("t"))
        store.replace_record_entity_relations.assert_awaited_once()
        record_id, collections, origin, edges = store.replace_record_entity_relations.await_args.args
        assert (record_id, collections, origin) == ("rec-1", ["users", "person"], "INFERRED")
        assert [e["_to"] for e in edges] == ["users/u-ann"]

    async def test_a_new_record_that_names_nobody_is_left_alone(self) -> None:
        store = _store()
        file_record = FileRecord(record_type=RecordType.FILE, is_file=True, extension="txt", **BASE)
        assert await link_record_people(file_record, store, logging.getLogger("t"), may_have_edges=False) == 0
        store.replace_record_entity_relations.assert_not_awaited()

    async def test_a_failed_member_read_is_raised_not_read_as_nobody(self) -> None:
        """Read as "not a member" it would commit the record without the edge
        (or with a stand-in person) until the record next changes."""
        import pytest

        store = _store()
        store.get_users_by_emails.side_effect = RuntimeError("db")
        with pytest.raises(RuntimeError, match="db"):
            await link_record_people(
                _mail(from_email="ann@acme.com", to_emails=["bob@acme.com"]), store, logging.getLogger("t"),
            )
        assert _written(store) == []
        store.replace_record_entity_relations.assert_not_awaited()  # the old edges survive a failed read

    async def test_member_reads_ask_to_raise_and_the_email_read_is_scoped_to_the_org(self) -> None:
        store = _store()
        await link_record_people(_mail(from_email="ann@acme.com"), store, logging.getLogger("t"))
        store.get_users_by_emails.assert_awaited_once_with(["ann@acme.com"], raise_on_error=True, org_id="org-1")

    async def test_another_orgs_user_with_the_address_does_not_hide_this_orgs_member(self) -> None:
        """The same address in a second org must not decide the answer: the
        lookup is for this record's org, wherever else the address exists."""
        store = _store()
        users = {("org-2", "ann@acme.com"): SimpleNamespace(id="u-other", org_id="org-2"),
                 ("org-1", "ann@acme.com"): SimpleNamespace(id="u-ann", org_id="org-1")}
        store.get_users_by_emails.side_effect = lambda emails, org_id=None, **_: {
            e: users[(org_id, e)] for e in emails if (org_id, e) in users
        }
        await link_record_people(_mail(from_email="ann@acme.com"), store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    async def test_the_number_of_edges_per_record_is_capped(self, monkeypatch) -> None:
        monkeypatch.setattr(record_people, "MAX_LINKED_PEOPLE", 2)
        store = _store()
        await link_record_people(
            _mail(from_email="ann@acme.com", to_emails=["bob@acme.com", "cat@acme.com"]), store, logging.getLogger("t"),
        )
        assert len(_written(store)) == 2


    @pytest.mark.parametrize("cap", [100, 2])
    async def test_a_one_person_role_named_twice_links_only_the_first(self, monkeypatch, cap: int) -> None:
        """A mail's sender and the base record's author are both AUTHORED_BY; a ticket's creator field and the base
        creator both CREATED_BY. The record query reads someone else in such a role as ruling a person out, so the
        writer keeps one: the typed field's. Under the edge cap the one kept is the same."""
        monkeypatch.setattr(record_people, "MAX_LINKED_PEOPLE", cap)
        store = _store()
        mail = _mail(from_email="ann@acme.com", to_emails=["cat@acme.com"],
                     authored_by=SourcePerson(email="bob@acme.com"), created_by=SourcePerson(source_id="src-dan"))
        await link_record_people(mail, store, logging.getLogger("t"))
        authors = [e["_to"] for e in _written(store) if e["edgeType"] == "AUTHORED_BY"]
        assert authors == ["users/u-ann"]
        assert len(_written(store)) == min(cap, 3)  # ann, cat, dan: bob's second AUTHORED_BY takes no slot

        store = _store()
        ticket = TicketRecord(record_type=RecordType.TICKET, creator_email="bob@acme.com",
                              created_by=SourcePerson(email="cat@acme.com"), **BASE)
        await link_record_people(ticket, store, logging.getLogger("t"))
        assert [e["_to"] for e in _written(store) if e["edgeType"] == "CREATED_BY"] == ["users/u-bob"]

    async def test_the_same_person_named_twice_in_a_one_person_role_is_one_edge(self) -> None:
        store = _store()
        mail = _mail(from_email="Ann <ann@acme.com>", authored_by=SourcePerson(source_id="src-ann"))
        await link_record_people(mail, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    async def test_a_role_that_holds_many_people_keeps_them_all(self) -> None:
        store = _store()
        pr = PullRequestRecord(record_type=RecordType.PULL_REQUEST, assignee_email=["ann@acme.com", "bob@acme.com"],
                               review_email=["bob@acme.com", "cat@acme.com"], **BASE)
        await link_record_people(pr, store, logging.getLogger("t"))
        assert sorted(_edges(store)) == [("users/u-ann", "ASSIGNED_TO"), ("users/u-bob", "ASSIGNED_TO"),
                                         ("users/u-bob", "REVIEWED_BY"), ("users/u-cat", "REVIEWED_BY")]


class TestReviewFixes:
    async def test_a_display_name_with_a_comma_keeps_the_address(self) -> None:
        """Gmail splits the header on every comma: '"Doe, John" <j@x.com>'
        reaches us as two fragments."""
        store = _store()
        mail = _mail(from_email="ann@acme.com", to_emails=['"Doe', 'John" <bob@acme.com>', "cat@acme.com, ann@acme.com"])
        await link_record_people(mail, store, logging.getLogger("t"))
        assert ("users/u-bob", "ADDRESSED_TO") in _edges(store)
        assert ("users/u-cat", "ADDRESSED_TO") in _edges(store)

    async def test_a_user_of_another_org_is_never_linked(self) -> None:
        store = _store()
        store.get_users_by_emails.side_effect = lambda emails, **_: {e: SimpleNamespace(id="u-x", org_id="org-2") for e in emails}
        await link_record_people(_mail(from_email="ann@acme.com"), store, logging.getLogger("t"))
        # The lookup answered, so the record's edges were replaced: it is the
        # org check, not a failed lookup, that wrote none.
        store.replace_record_entity_relations.assert_awaited_once()
        assert _written(store) == []

    async def test_lookups_are_capped_not_only_edges(self, monkeypatch) -> None:
        monkeypatch.setattr(record_people, "MAX_PERSON_LOOKUPS", 3)
        store = _store()
        mail = _mail(from_email="ann@acme.com", to_emails=[f"x{i}@else.com" for i in range(50)])
        await link_record_people(mail, store, logging.getLogger("t"))
        assert store.get_users_by_emails.await_args.args[0] == ["ann@acme.com", "x0@else.com", "x1@else.com"]

    async def test_a_rejected_new_edge_type_does_not_fail_the_record(self, caplog) -> None:
        """During a rolling deploy an old pod can restore an edge-type enum
        without the new types; those edges are derived data and must not
        abort the record's sync. Long-standing types still raise."""
        store = _store()

        async def _replace(_record_id: str, _collections: list, _origin: str, edges: list, **_: object) -> None:
            if any(e["edgeType"] == "ADDRESSED_TO" for e in edges):
                raise RuntimeError("Document does not match the entity relations schema")

        store.replace_record_entity_relations = AsyncMock(side_effect=_replace)
        with caplog.at_level(logging.WARNING, logger="t"):
            await link_record_people(
                TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE),
                store, logging.getLogger("t"),
            )
            await link_record_people(_mail(from_email="ann@acme.com", to_emails=["bob@acme.com"]), store, logging.getLogger("t"))
        assert "rec-1" in caplog.text
        # The mail names only new types, so nothing is left to fall back to and its old links stay:
        # one write each, and no empty replace, which would clear them.
        assert store.replace_record_entity_relations.await_count == 2
        assert all(c.args[3] for c in store.replace_record_entity_relations.await_args_list)

    async def test_a_failure_that_is_not_a_rejection_keeps_the_new_types_links(self) -> None:
        # The fallback replace leaves out the new types, so running it on a one-off error would delete those links.
        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=RuntimeError("connection reset by peer"))
        with pytest.raises(RuntimeError, match="connection reset"):
            await link_record_people(
                TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com",
                             authored_by=SourcePerson(email="bob@acme.com"), **BASE),
                store, logging.getLogger("t"),
            )
        assert store.replace_record_entity_relations.await_count == 1

    async def test_a_rejected_new_edge_type_falls_back_to_the_established_ones(self) -> None:
        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=[RuntimeError("schema"), None])
        written = await link_record_people(
            TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com",
                         authored_by=SourcePerson(email="bob@acme.com"), **BASE),
            store, logging.getLogger("t"),
        )
        retried = store.replace_record_entity_relations.await_args_list[1].args[3]
        assert retried and all(e["edgeType"] not in _NEW_EDGE_TYPES for e in retried)
        assert written == len(retried)

    async def test_long_standing_edge_types_still_raise(self) -> None:
        import pytest

        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(RuntimeError):
            await link_record_people(
                TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE),
                store, logging.getLogger("t"),
            )


class TestFailuresTheCallerMustSee:
    """A conflict the caller retries, or a failure that ended its transaction,
    is raised; any other failure keeps the record's sync going."""

    @staticmethod
    def _ticket() -> TicketRecord:
        return TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE)

    async def test_a_failed_replace_is_raised_when_the_caller_needs_it(self) -> None:
        import pytest

        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=RuntimeError("deadlock"))
        with pytest.raises(RuntimeError, match="deadlock"):
            await link_record_people(self._ticket(), store, logging.getLogger("t"), lambda exc: True)

    async def test_a_failed_person_write_is_raised_when_the_caller_needs_it(self) -> None:
        import pytest

        store = _person_store()
        store.upsert_person_by_source_key = AsyncMock(side_effect=RuntimeError("deadlock"))
        file_record = _file(last_modified_by=SourcePerson(source_id="acc-9"))
        with pytest.raises(RuntimeError, match="deadlock"):
            await link_record_people(file_record, store, logging.getLogger("t"), lambda exc: True)

    async def test_a_failed_new_edge_write_is_raised_when_the_caller_needs_it(self) -> None:
        import pytest

        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=RuntimeError("deadlock"))
        with pytest.raises(RuntimeError, match="deadlock"):
            await link_record_people(
                _mail(from_email="ann@acme.com"), store, logging.getLogger("t"), lambda exc: True,
            )

    async def test_a_failed_replace_of_long_standing_types_is_raised(self) -> None:
        """The replace is one call: the old edges are kept, and the record is retried."""
        import pytest

        store = _store()
        store.replace_record_entity_relations = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await link_record_people(self._ticket(), store, logging.getLogger("t"), lambda exc: False)
        store.replace_record_entity_relations.assert_awaited_once()


def test_hidden_email_ticket_fields_survive_a_graph_round_trip() -> None:
    ticket = TicketRecord(
        record_type=RecordType.TICKET, is_email_hidden=True, assignee_source_id=["src-ann"],
        reporter_source_id="src-dan", **BASE,
    )
    record_doc = {**ticket.to_arango_base_record(), "_key": ticket.id}
    again = TicketRecord.from_arango_record(ticket.to_arango_record(), record_doc)
    assert (again.is_email_hidden, again.assignee_source_id, again.reporter_source_id) == (True, ["src-ann"], "src-dan")


def _file(**kw: object) -> FileRecord:
    return FileRecord(record_type=RecordType.FILE, is_file=True, extension="pdf", **{**BASE, **kw})


def _person_store() -> MagicMock:
    """A store that also creates person nodes for people who are not members."""
    store = _store()
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.is_transient_error = MagicMock(return_value=False)
    store.upsert_person_by_email = AsyncMock(side_effect=lambda person, **_: f"p-{person.email}")
    store.upsert_person_by_source_key = AsyncMock(side_effect=lambda person, **_: f"p-{person.source_key}")
    return store


class TestSourcePeople:
    """Records without their own person fields (files, pages) name people
    through SourcePerson: author, creator, last editor, owners."""

    def test_the_roles_come_from_the_record_fields(self) -> None:
        f = _file(
            authored_by=SourcePerson(email="ann@acme.com"),
            last_modified_by=SourcePerson(source_id="src-dan"),
            owners=[SourcePerson(email="bob@acme.com")],
        )
        assert [(link.edge_type, link.email or link.source_id) for link in person_links(f)] == [
            (EntityRelations.AUTHORED_BY, "ann@acme.com"),
            (EntityRelations.LAST_MODIFIED_BY, "src-dan"),
            (EntityRelations.OWNED_BY, "bob@acme.com"),
        ]

    def test_an_uploader_is_a_creator_not_an_author(self) -> None:
        f = _file(created_by=SourcePerson(email="ann@acme.com"))
        assert [link.edge_type for link in person_links(f)] == [EntityRelations.CREATED_BY]

    def test_service_accounts_and_unidentified_people_are_skipped(self) -> None:
        f = _file(
            authored_by=SourcePerson(email="bot@acme.com", is_service_account=True),
            last_modified_by=SourcePerson(display_name="Someone"),
        )
        assert person_links(f) == []

    def test_typed_records_keep_their_links_and_add_the_source_people(self) -> None:
        mail = _mail(from_email="ann@acme.com", last_modified_by=SourcePerson(email="bob@acme.com"))
        assert {link.edge_type for link in person_links(mail)} == {
            EntityRelations.AUTHORED_BY, EntityRelations.LAST_MODIFIED_BY,
        }

    async def test_members_are_linked_by_email_or_source_id(self) -> None:
        store = _person_store()
        f = _file(authored_by=SourcePerson(email="ann@acme.com"), last_modified_by=SourcePerson(source_id="src-dan"))
        await link_record_people(f, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY"), ("users/u-dan", "LAST_MODIFIED_BY")}
        store.upsert_person_by_email.assert_not_awaited()

    async def test_a_non_member_author_gets_a_person_node(self) -> None:
        store = _person_store()
        f = _file(
            authored_by=SourcePerson(email="Eve@Partner.com", display_name="Eve"),
            last_modified_by=SourcePerson(source_id="acc-9", display_name="Finn"),
        )
        await link_record_people(f, store, logging.getLogger("t"))
        assert _edges(store) == {
            ("person/p-eve@partner.com", "AUTHORED_BY"),
            ("person/p-conn-1:acc-9", "LAST_MODIFIED_BY"),
        }
        (by_email,) = [c.args[0] for c in store.upsert_person_by_email.await_args_list]
        assert (by_email.email, by_email.org_id, by_email.full_name) == ("eve@partner.com", "org-1", "Eve")
        (by_source,) = [c.args[0] for c in store.upsert_person_by_source_key.await_args_list]
        assert (by_source.email, by_source.source_key, by_source.full_name) == (None, "conn-1:acc-9", "Finn")

    async def test_a_mail_recipient_who_is_not_a_member_gets_no_node(self) -> None:
        store = _person_store()
        await link_record_people(_mail(from_email="eve@partner.com", to_emails=["stranger@else.com"]),
                                 store, logging.getLogger("t"))
        assert _edges(store) == {("person/p-eve@partner.com", "AUTHORED_BY")}
        assert [c.args[0].email for c in store.upsert_person_by_email.await_args_list] == ["eve@partner.com"]

    async def test_a_failed_person_write_skips_only_that_person(self) -> None:
        store = _person_store()
        store.upsert_person_by_source_key = AsyncMock(side_effect=RuntimeError("schema"))
        f = _file(authored_by=SourcePerson(email="ann@acme.com"), last_modified_by=SourcePerson(source_id="acc-9"))
        await link_record_people(f, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    async def test_both_member_and_person_edges_are_cleared_first(self) -> None:
        store = _person_store()
        await link_record_people(_file(authored_by=SourcePerson(email="ann@acme.com")), store, logging.getLogger("t"))
        assert store.replace_record_entity_relations.await_args.args[1] == ["users", "person"]

    async def test_a_record_that_names_nobody_costs_nothing(self) -> None:
        store = _person_store()
        assert await link_record_people(_file(), store, logging.getLogger("t"), may_have_edges=False) == 0
        store.replace_record_entity_relations.assert_not_awaited()


class TestReviewFixesAuthorship:
    async def test_a_known_person_is_read_not_written(self) -> None:
        """A write takes the node's lock inside the sync transaction; two syncs
        naming the same outsider then collide, so an existing node is only read."""
        store = _person_store()
        store.get_person_by_email = AsyncMock(return_value=SimpleNamespace(id="p-eve"))
        await link_record_people(_file(authored_by=SourcePerson(email="eve@partner.com")), store, logging.getLogger("t"))
        assert _edges(store) == {("person/p-eve", "AUTHORED_BY")}
        store.upsert_person_by_email.assert_not_awaited()

    @pytest.mark.parametrize(("stored", "named", "written"), [(None, "Eve Adams", ["Eve Adams"]), ("Eve A.", "Eve Adams", []), (None, None, [])])
    async def test_a_known_person_without_a_name_gets_it_and_one_with_a_name_is_not_written(
        self, stored: str | None, named: str | None, written: list[str],
    ) -> None:
        store = _person_store()
        store.batch_update_nodes = AsyncMock(return_value=True)
        store.get_person_by_source_key = AsyncMock(return_value=SimpleNamespace(id="p-acc", full_name=stored))
        await link_record_people(_file(authored_by=SourcePerson(source_id="acc-9", display_name=named)), store, logging.getLogger("t"))
        assert _edges(store) == {("person/p-acc", "AUTHORED_BY")}
        writes = [c.args for c in store.batch_update_nodes.await_args_list]
        assert [(n["id"], n["fullName"], coll) for (n,), coll in writes] == [("p-acc", name, "person") for name in written]
        store.get_person_by_source_key.assert_awaited_once()

    async def test_a_person_known_by_source_key_is_found_before_email(self) -> None:
        store = _person_store()
        store.get_person_by_source_key = AsyncMock(return_value=SimpleNamespace(id="p-acc"))
        await link_record_people(
            _file(authored_by=SourcePerson(source_id="acc-9", email="eve@partner.com")), store, logging.getLogger("t"),
        )
        assert _edges(store) == {("person/p-acc", "AUTHORED_BY")}
        store.get_person_by_source_key.assert_awaited_once_with("conn-1:acc-9", "org-1")

    async def test_a_new_email_person_also_records_its_source_key(self) -> None:
        store = _person_store()
        await link_record_people(
            _file(authored_by=SourcePerson(source_id="acc-9", email="eve@partner.com")), store, logging.getLogger("t"),
        )
        (person,) = [c.args[0] for c in store.upsert_person_by_email.await_args_list]
        assert (person.email, person.source_key) == ("eve@partner.com", "conn-1:acc-9")

    async def test_a_write_conflict_fails_the_record_so_its_transaction_retries(self) -> None:
        store = _person_store()
        conflict = RuntimeError("[1200] timeout waiting to lock key")
        store.upsert_person_by_email = AsyncMock(side_effect=conflict)
        store.is_transient_error = MagicMock(side_effect=lambda exc: exc is conflict)
        with pytest.raises(RuntimeError, match="1200"):
            await link_record_people(_file(authored_by=SourcePerson(email="eve@partner.com")), store, logging.getLogger("t"))

    async def test_an_updated_record_that_names_nobody_loses_its_old_edges(self) -> None:
        store = _person_store()
        await link_record_people(_file(), store, logging.getLogger("t"), may_have_edges=True)
        assert store.replace_record_entity_relations.await_args.args[1:] == (["users", "person"], "INFERRED", [])

    def test_an_unset_key_is_left_out_of_the_stored_person(self) -> None:
        """An older pod can restore the old strict schema (email required, no
        sourceKey) mid-rollout; an email person must still validate against it."""
        assert "sourceKey" not in Person(email="eve@partner.com", org_id="o").to_arango_person()
        assert "email" not in Person(source_key="c:a", org_id="o").to_arango_person()

    async def test_another_orgs_user_with_the_address_is_not_made_a_person_here(self) -> None:
        """Email lookups are not org-scoped: if they answer with another org's
        user, this org's member must not be recorded as an outside person."""
        store = _person_store()
        store.get_users_by_emails = AsyncMock(
            side_effect=lambda emails, **_: {e: SimpleNamespace(id="u-x", org_id="org-2") for e in emails},
        )
        await link_record_people(_file(authored_by=SourcePerson(email="ann@acme.com")), store, logging.getLogger("t"))
        assert _written(store) == []
        store.upsert_person_by_email.assert_not_awaited()


class TestTicketsNamedBySourceId:
    """Jira with hidden emails, and personal Jira (no user directory), name a
    ticket's people only by account id."""

    def _ticket(self) -> TicketRecord:
        return TicketRecord(
            record_type=RecordType.TICKET, is_email_hidden=True,
            assignee="Ann Lee", assignee_source_id=["acc-ann"],
            reporter_name="Dan Roe", reporter_source_id="acc-dan",
            created_by=SourcePerson(source_id="acc-eve", display_name="Eve Poe"),
            **BASE,
        )

    async def test_non_members_get_person_nodes_named_after_them(self) -> None:
        store = _person_store()
        await link_record_people(self._ticket(), store, logging.getLogger("t"))
        assert _edges(store) == {
            ("person/p-conn-1:acc-ann", "ASSIGNED_TO"),
            ("person/p-conn-1:acc-dan", "REPORTED_BY"),
            ("person/p-conn-1:acc-eve", "CREATED_BY"),
        }
        names = {c.args[0].source_key: c.args[0].full_name for c in store.upsert_person_by_source_key.await_args_list}
        assert names == {"conn-1:acc-ann": "Ann Lee", "conn-1:acc-dan": "Dan Roe", "conn-1:acc-eve": "Eve Poe"}
        store.upsert_person_by_email.assert_not_awaited()

    async def test_members_resolve_by_their_source_id(self) -> None:
        store = _person_store()
        ticket = self._ticket().model_copy(update={"assignee_source_id": ["src-ann"], "reporter_source_id": "src-dan"})
        await link_record_people(ticket, store, logging.getLogger("t"))
        assert {e for e in _edges(store) if e[0].startswith("users/")} == {
            ("users/u-ann", "ASSIGNED_TO"), ("users/u-dan", "REPORTED_BY"),
        }


class TestEmailLookupsStayInTheOrg:
    """An address is not unique across orgs: unscoped, the lookup could answer
    with another org's user, which is refused, and this org's member
    would never be read."""

    async def test_the_email_lookup_is_scoped_to_the_records_org(self) -> None:
        store = _store()

        await link_record_people(_mail(from_email="ann@acme.com"), store, logging.getLogger("t"))

        assert store.get_users_by_emails.await_args.kwargs["org_id"] == BASE["org_id"]
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}


class TestPlaceholders:
    async def test_a_placeholder_leaves_the_real_records_people_alone(self) -> None:
        """A stub saved over the record it stands for names no one, so linking
        it would delete that record's person edges and write none."""
        store = _store()
        stub = TicketRecord(
            record_type=RecordType.TICKET, assignee_email="ann@acme.com", is_placeholder=True, **BASE,
        )

        assert await link_record_people(stub, store, logging.getLogger("t")) == 0

        store.replace_record_entity_relations.assert_not_awaited()
        store.get_users_by_emails.assert_not_awaited()


class TestABugIsNotAFailedLookup:
    """A store called with arguments it does not take raises TypeError. Read
    as a failed lookup, the record kept its old edges and the call was never
    seen to be wrong, in production or in a test whose stub did not match."""

    @pytest.mark.parametrize("error", [TypeError("unexpected keyword argument 'org_id'"), AttributeError("x")])
    @pytest.mark.parametrize("failing", ["get_users_by_emails", "replace_record_entity_relations"])
    async def test_a_programming_error_is_raised(self, failing: str, error: Exception) -> None:
        store = _store()
        getattr(store, failing).side_effect = error
        with pytest.raises(type(error)):
            await link_record_people(_mail(from_email="ann@acme.com"), store, logging.getLogger("t"))


class _LinkStore:
    """Edges held as an atomic replace keeps them: a write that fails leaves them as they were."""

    def __init__(self, edges: list[dict], fail: bool = False) -> None:
        self.edges, self.fail = edges, fail
        self.get_users_by_emails = AsyncMock(
            side_effect=lambda emails, **_: {e: SimpleNamespace(id=MEMBERS[e]) for e in emails if e in MEMBERS},
        )

    async def replace_record_entity_relations(
        self, record_id, collections, origin, edges, *, keep_edge_types=(),
    ) -> None:
        if self.fail:
            raise RuntimeError("write failed")
        self.kept_types = list(keep_edge_types)
        self.edges = [
            e for e in self.edges
            if e["edgeType"] in keep_edge_types
            or not (e["_to"].split("/")[0] in collections and e.get("origin", "INFERRED") == origin)
        ] + edges


class TestAtomicReplace:
    OLD = {"_from": "records/rec-1", "_to": "users/u-old", "edgeType": "ASSIGNED_TO", "origin": "INFERRED"}
    KEPT = {"_from": "records/rec-1", "_to": "organizations/o", "edgeType": "FOR_ACCOUNT", "origin": "INFERRED"}

    async def test_a_successful_replace_leaves_exactly_the_new_set(self) -> None:
        store = _LinkStore([dict(self.OLD), dict(self.KEPT)])
        ticket = TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE)
        await link_record_people(ticket, store, logging.getLogger("t"))
        assert sorted((e["_to"], e["edgeType"]) for e in store.edges) == [
            ("organizations/o", "FOR_ACCOUNT"), ("users/u-ann", "ASSIGNED_TO"),
        ]

    async def test_a_failed_write_keeps_the_old_person_edges(self) -> None:
        store = _LinkStore([dict(self.OLD), dict(self.KEPT)], fail=True)
        ticket = TicketRecord(record_type=RecordType.TICKET, assignee_email="ann@acme.com", **BASE)
        with pytest.raises(RuntimeError, match="write failed"):
            await link_record_people(ticket, store, logging.getLogger("t"))
        assert store.edges == [self.OLD, self.KEPT]


def _kept(store: MagicMock) -> list:
    return list(store.replace_record_entity_relations.await_args.kwargs["keep_edge_types"])


class TestSharedWith:
    async def test_each_direct_share_gets_a_shared_with_edge(self) -> None:
        store = _person_store()
        record = _file(shared_with=[
            SourcePerson(email="bob@acme.com"), SourcePerson(source_id="p9", email="out@ext.test"),
        ])
        await link_record_people(record, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-bob", "SHARED_WITH"), ("person/p-out@ext.test", "SHARED_WITH")}

    async def test_unsharing_drops_the_edge(self) -> None:
        store = _person_store()
        await link_record_people(_file(shared_with=[]), store, logging.getLogger("t"))
        assert not any(e["edgeType"] == "SHARED_WITH" for e in _written(store))
        # A connector that does not write commenters keeps the stored ones, whatever else it reads.
        assert _kept(store) == ["COMMENTED_BY"]

    async def test_unknown_shared_with_keeps_stored_edges(self) -> None:
        store = _person_store()
        record = _file(owners=[SourcePerson(email="ann@acme.com")])
        assert record.shared_with is None
        await link_record_people(record, store, logging.getLogger("t"))
        assert _kept(store) == ["SHARED_WITH", "COMMENTED_BY"]
        assert _edges(store) == {("users/u-ann", "OWNED_BY")}

    async def test_the_fallback_replace_keeps_them_too(self) -> None:
        store = _person_store()
        store.replace_record_entity_relations = AsyncMock(side_effect=[RuntimeError("schema violation"), None])
        ticket = TicketRecord(
            record_type=RecordType.TICKET, assignee_email="ann@acme.com",
            owners=[SourcePerson(email="bob@acme.com")], **BASE,
        )
        await link_record_people(ticket, store, logging.getLogger("t"))
        calls = store.replace_record_entity_relations.await_args_list
        assert [c.kwargs["keep_edge_types"] for c in calls] == [["SHARED_WITH", "COMMENTED_BY"]] * 2
        assert {e["edgeType"] for e in calls[1].args[-1]} == {"ASSIGNED_TO"}

    def test_shared_with_is_a_new_edge_type(self) -> None:
        assert "SHARED_WITH" in _NEW_EDGE_TYPES

    async def test_an_owner_is_not_also_shared_with(self) -> None:
        store = _person_store()
        alice = SourcePerson(email="ann@acme.com")
        record = _file(owners=[alice], authored_by=alice, shared_with=[alice])
        await link_record_people(record, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "OWNED_BY"), ("users/u-ann", "AUTHORED_BY")}

    async def test_an_author_shared_directly_still_gets_shared_with(self) -> None:
        store = _person_store()
        bob = SourcePerson(email="bob@acme.com")
        record = _file(authored_by=bob, shared_with=[bob])
        await link_record_people(record, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-bob", "AUTHORED_BY"), ("users/u-bob", "SHARED_WITH")}

    async def test_shared_with_links_come_after_authorship_under_the_cap(self, monkeypatch) -> None:
        monkeypatch.setattr(record_people, "MAX_LINKED_PEOPLE", 2)
        store = _person_store()
        record = _file(
            owners=[SourcePerson(email="ann@acme.com")], last_modified_by=SourcePerson(email="bob@acme.com"),
            shared_with=[SourcePerson(email=f"x{i}@ext.test") for i in range(3)],
        )
        await link_record_people(record, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "OWNED_BY"), ("users/u-bob", "LAST_MODIFIED_BY")}


class TestOutsiderIdentity:
    async def test_an_outsider_known_by_email_is_matched_before_their_drive_id(self) -> None:
        store = _person_store()
        store.get_person_by_source_key = AsyncMock(return_value=SimpleNamespace(id="p-by-key"))
        store.get_person_by_email = AsyncMock(return_value=SimpleNamespace(id="p-by-email"))
        record = _file(shared_with=[SourcePerson(source_id="test", email="test@ext.test")])
        await link_record_people(record, store, logging.getLogger("t"))
        assert _edges(store) == {("person/p-by-email", "SHARED_WITH")}


class TestUnknownPeople:
    """A role the connector could not tell keeps its stored edges, and nothing is linked for it."""

    async def test_an_unknown_role_keeps_its_stored_edges_and_links_no_one(self) -> None:
        store = _person_store()
        record = _file(
            owners=[SourcePerson(source_id="p7")],
            last_modified_by=SourcePerson(email="ann@acme.com"),
            people_unknown=["OWNED_BY"],
            shared_with=[],
        )

        await link_record_people(record, store, logging.getLogger("t"))

        assert _kept(store) == ["OWNED_BY", "COMMENTED_BY"]
        assert _edges(store) == {("users/u-ann", "LAST_MODIFIED_BY")}
        store.upsert_person_by_source_key.assert_not_awaited()

    async def test_unknown_shares_and_an_unknown_role_are_both_kept(self) -> None:
        store = _person_store()
        record = _file(people_unknown=["LAST_MODIFIED_BY"])

        await link_record_people(record, store, logging.getLogger("t"))

        assert _kept(store) == ["LAST_MODIFIED_BY", "SHARED_WITH", "COMMENTED_BY"]


def _message(**kw: object) -> MessageRecord:
    return MessageRecord(record_type=RecordType.MESSAGE, **{**BASE, "connector_name": Connectors.SLACK_WORKSPACE, **kw})


class TestChatMessageAuthors:
    """A chat record holds a run of messages: every writer in it is linked as an author."""

    async def test_every_writer_of_a_burst_is_an_author(self) -> None:
        store = _store()
        message = _message(authors=[
            SourcePerson(source_id="src-ann"), SourcePerson(source_id="src-x", email="bob@acme.com"),
            SourcePerson(source_id="src-dan"),
        ])
        written = await link_record_people(message, store, logging.getLogger("t"))
        assert _edges(store) == {
            ("users/u-ann", "AUTHORED_BY"), ("users/u-bob", "AUTHORED_BY"), ("users/u-dan", "AUTHORED_BY"),
        }
        assert written == 3
        assert all(e["sourceTimestamp"] == 1000 for e in _written(store))

    async def test_a_rebuild_with_no_email_or_name_cached_keeps_the_member_as_author(self) -> None:
        # A reindex in a fresh process has empty user caches: the member is still found by their source id.
        store = _store()
        authors = message_authors([{"user": "src-ann", "text": "hi"}], {}, {})
        await link_record_people(_message(authors=authors), store, logging.getLogger("t"), may_have_edges=True)
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    @pytest.mark.parametrize("connector", [Connectors.SLACK, Connectors.SLACK_WORKSPACE])
    async def test_both_slack_connectors_link_every_writer(self, connector: Connectors) -> None:
        store = _store()
        message = _message(connector_name=connector, authors=[SourcePerson(source_id="src-ann"),
                                                              SourcePerson(source_id="src-dan")])
        await link_record_people(message, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY"), ("users/u-dan", "AUTHORED_BY")}

    async def test_another_sources_message_keeps_one_author(self) -> None:
        # A custom source pushes one message per record: it names one author, as every other record does.
        store = _store()
        message = _message(connector_name=Connectors.CUSTOM_SOURCE, authors=[SourcePerson(source_id="src-ann"),
                                                                            SourcePerson(source_id="src-dan")])
        await link_record_people(message, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    async def test_an_app_or_bot_writer_is_never_linked(self) -> None:
        store = _store()
        message = _message(authors=[SourcePerson(source_id="src-ann"),
                                    SourcePerson(source_id="src-dan", is_service_account=True)])
        await link_record_people(message, store, logging.getLogger("t"))
        assert _edges(store) == {("users/u-ann", "AUTHORED_BY")}

    async def test_writers_not_read_on_this_save_keep_their_stored_edges(self) -> None:
        store = _store()
        await link_record_people(_message(), store, logging.getLogger("t"), may_have_edges=True)
        assert "AUTHORED_BY" in store.replace_record_entity_relations.await_args.kwargs["keep_edge_types"]

    async def test_writers_read_as_none_replace_the_stored_edges(self) -> None:
        store = _store()
        await link_record_people(_message(authors=[]), store, logging.getLogger("t"), may_have_edges=True)
        assert "AUTHORED_BY" not in store.replace_record_entity_relations.await_args.kwargs["keep_edge_types"]

    async def test_a_mail_still_holds_one_author(self) -> None:
        store = _store()
        mail = _mail(from_email="ann@acme.com", authored_by=SourcePerson(email="bob@acme.com"))
        await link_record_people(mail, store, logging.getLogger("t"))
        assert [e for e in _edges(store) if e[1] == "AUTHORED_BY"] == [("users/u-ann", "AUTHORED_BY")]
