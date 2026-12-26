"""One account, one person node: the identity namespaces and the person keys they give.

Atlassian states that an account id is unique across its Cloud products: "accountId: The account ID of the user,
which uniquely identifies the user across all Atlassian products" (Jira Cloud REST API v3, the User object,
https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-users/; the Confluence Cloud REST API's
User object says the same of its ``accountId``). Jira Cloud and Confluence Cloud therefore share one namespace.
Data Center ids are per server and stay per connector.
"""
from __future__ import annotations

import logging

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.core.interfaces.connector import identity
from app.connectors.core.interfaces.connector.identity import (
    ATLASSIAN_CLOUD,
    IDENTITY_NAMESPACES,
    LOCAL_KEY_PREFIX,
    identity_namespace,
    person_source_key,
)
from app.models.entities import (
    Person,
    RecordType,
    SourcePerson,
    TicketRecord,
    WebpageRecord,
)
from app.services.graph_db.common.people_merge import MERGED_KEY_PREFIX

# A namespace joins only with the source's own statement that its ids are global across the connectors in it.
CITED = {ATLASSIAN_CLOUD: "https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-users/"}


def test_only_cited_namespaces_are_registered() -> None:
    assert set(IDENTITY_NAMESPACES) == set(CITED)
    assert IDENTITY_NAMESPACES[ATLASSIAN_CLOUD] == {
        Connectors.JIRA.value, Connectors.JIRA_CLOUD_PERSONAL.value, Connectors.CONFLUENCE.value,
    }


def test_a_namespace_registered_without_a_citation_fails_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(identity.IDENTITY_NAMESPACES, "google", frozenset({Connectors.GOOGLE_MAIL.value}))
    with pytest.raises(AssertionError):
        test_only_cited_namespaces_are_registered()


def test_no_namespace_starts_with_the_prefix_of_internal_keys() -> None:
    """``~local:`` and ``~merged:`` keys are told apart from ``"<namespace>:"`` and ``"<connector id>:"`` ones by the ``~``;
    a minted connector id is a UUID (``test_connector_registry.py``)."""
    assert LOCAL_KEY_PREFIX.startswith("~") and MERGED_KEY_PREFIX.startswith("~")
    assert [ns for ns in IDENTITY_NAMESPACES if ns.startswith("~")] == []


def test_a_namespace_that_starts_with_the_internal_prefix_fails_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(identity.IDENTITY_NAMESPACES, "~x", frozenset({Connectors.GOOGLE_MAIL.value}))
    with pytest.raises(AssertionError):
        test_no_namespace_starts_with_the_prefix_of_internal_keys()


@pytest.mark.parametrize("name", [Connectors.JIRA_DATA_CENTER, Connectors.CONFLUENCE_DATA_CENTER,
                                  Connectors.GITHUB, Connectors.GOOGLE_MAIL, Connectors.SLACK])
def test_every_other_connector_keeps_its_own_key(name: Connectors) -> None:
    assert identity_namespace(name) is None
    assert person_source_key(name, "conn-1", "acc-1") == "conn-1:acc-1"


def test_jira_and_confluence_cloud_key_an_account_alike() -> None:
    keys = {person_source_key(name, f"conn-{name.value}", "acc-1")
            for name in (Connectors.JIRA, Connectors.CONFLUENCE, Connectors.JIRA_CLOUD_PERSONAL)}
    assert keys == {"atlassian-cloud:acc-1"}


class _PeopleStore:
    """In memory: person nodes by key, email and source key."""

    def __init__(self) -> None:
        self.people: dict[str, Person] = {}

    async def get_users_by_emails(self, emails: list[str], **_: object) -> dict:
        return {}

    async def get_user_by_source_id(self, *_: object, **__: object) -> None:
        return None

    async def get_person_by_email(self, email: str, org_id: str, **_: object) -> Person | None:
        return next((p for p in self.people.values() if p.email == email and p.org_id == org_id), None)

    async def get_person_by_source_key(self, source_key: str, org_id: str) -> Person | None:
        return next((p for p in self.people.values() if p.source_key == source_key and p.org_id == org_id), None)

    async def upsert_person_by_source_key(self, person: Person, **_: object) -> str:
        found = await self.get_person_by_source_key(person.source_key, person.org_id)
        if found:
            return found.id
        self.people[person.id] = person
        return person.id

    async def upsert_person_by_email(self, person: Person, **_: object) -> str:
        found = await self.get_person_by_email(person.email, person.org_id)
        if found:
            return found.id
        self.people[person.id] = person
        return person.id

    async def batch_update_nodes(self, nodes: list[dict], collection: str) -> bool:
        return True

    async def replace_record_entity_relations(self, *_: object, **__: object) -> None:
        return None

    def is_transient_error(self, error: BaseException) -> bool:
        return False


def _base(connector: Connectors, connector_id: str, n: int) -> dict:
    return {"id": f"rec-{connector_id}-{n}", "org_id": "org-1", "external_record_id": f"ext-{n}", "record_name": "r",
            "origin": OriginTypes.CONNECTOR.value, "connector_name": connector, "connector_id": connector_id,
            "version": 1, "source_created_at": 1000, "source_updated_at": 2000}


def _ticket(connector: Connectors, connector_id: str, account: str, n: int = 1) -> TicketRecord:
    # A hidden email: the person is named by account id only.
    return TicketRecord(record_type=RecordType.TICKET, is_email_hidden=True, assignee_source_id=[account],
                        assignee="Ann", **_base(connector, connector_id, n))


def _page(connector: Connectors, connector_id: str, account: str, n: int = 1) -> WebpageRecord:
    return WebpageRecord(record_type=RecordType.CONFLUENCE_PAGE,
                         authored_by=SourcePerson(source_id=account, display_name="Ann"),
                         **_base(connector, connector_id, n))


async def _link(store: _PeopleStore, *records: object) -> None:
    for record in records:
        await link_record_people(record, store, logging.getLogger("t"))


async def test_one_account_seen_by_jira_and_confluence_is_one_person() -> None:
    store = _PeopleStore()
    await _link(store, _ticket(Connectors.JIRA, "jira-1", "acc-1"), _page(Connectors.CONFLUENCE, "conf-1", "acc-1"))
    assert [p.source_key for p in store.people.values()] == ["atlassian-cloud:acc-1"]


async def test_two_jira_cloud_sites_share_the_person_too() -> None:
    store = _PeopleStore()
    await _link(store, _ticket(Connectors.JIRA, "jira-1", "acc-1"), _ticket(Connectors.JIRA, "jira-2", "acc-1", 2))
    assert len(store.people) == 1


async def test_data_center_servers_keep_a_person_each() -> None:
    store = _PeopleStore()
    await _link(store, _ticket(Connectors.JIRA_DATA_CENTER, "dc-1", "jdoe"),
                _ticket(Connectors.JIRA_DATA_CENTER, "dc-2", "jdoe", 2))
    assert sorted(p.source_key for p in store.people.values()) == ["dc-1:jdoe", "dc-2:jdoe"]


async def test_one_name_on_two_accounts_is_two_people() -> None:
    store = _PeopleStore()
    await _link(store, _ticket(Connectors.JIRA, "jira-1", "acc-1"), _page(Connectors.CONFLUENCE, "conf-1", "acc-2"))
    assert sorted(p.source_key for p in store.people.values()) == ["atlassian-cloud:acc-1", "atlassian-cloud:acc-2"]
    assert {p.full_name for p in store.people.values()} == {"Ann"}


async def test_a_person_stored_under_the_connectors_own_key_is_kept() -> None:
    # Written before the connector joined the namespace: found, and no second node is made for the same account.
    store = _PeopleStore()
    old = Person(source_key="jira-1:acc-1", org_id="org-1", full_name="Ann")
    store.people[old.id] = old
    await _link(store, _ticket(Connectors.JIRA, "jira-1", "acc-1"))
    assert list(store.people) == [old.id]


async def test_another_connectors_old_key_is_left_to_the_merge_job() -> None:
    # The read looks up this connector's own old key only; Confluence's node for the account is folded in later.
    store = _PeopleStore()
    old = Person(source_key="conf-1:acc-1", org_id="org-1")
    store.people[old.id] = old
    await _link(store, _ticket(Connectors.JIRA, "jira-1", "acc-1"))
    assert sorted(p.source_key for p in store.people.values()) == ["atlassian-cloud:acc-1", "conf-1:acc-1"]


# An id from a Cloud payload's fallback fields (``userKey``, ``key``, ``name``) is not an account id: it names nobody
# across products, so it keeps a key of its connector's own, one the merge job never folds.


def _cloud_ticket_named_by(user: dict, connector: Connectors, connector_id: str) -> TicketRecord:
    from app.connectors.sources.atlassian.core.people import jira_user, ticket_people

    people = ticket_people(None, jira_user(user, {}), None)
    return TicketRecord(record_type=RecordType.TICKET, **people, **_base(connector, connector_id, 1))


def _cloud_page_named_by(user: dict, connector: Connectors, connector_id: str) -> WebpageRecord:
    from app.connectors.sources.atlassian.core.people import confluence_people

    return WebpageRecord(record_type=RecordType.CONFLUENCE_PAGE, **confluence_people({"history": {"createdBy": user}}),
                         **_base(connector, connector_id, 2))


async def test_a_fallback_id_keeps_a_key_of_its_connector_on_jira_and_on_confluence() -> None:
    store = _PeopleStore()
    await _link(store, _cloud_ticket_named_by({"key": "jdoe", "displayName": "J"}, Connectors.JIRA, "jira-1"),
                _cloud_page_named_by({"userKey": "jdoe", "displayName": "J"}, Connectors.CONFLUENCE, "conf-1"))
    keys = sorted(p.source_key for p in store.people.values())
    assert keys == ["~local:conf-1:jdoe", "~local:jira-1:jdoe"]


async def test_an_account_id_from_the_same_payloads_takes_the_namespace_key() -> None:
    store = _PeopleStore()
    await _link(store, _cloud_ticket_named_by({"accountId": "acc-1", "key": "jdoe"}, Connectors.JIRA, "jira-1"),
                _cloud_page_named_by({"accountId": "acc-1", "userKey": "jdoe"}, Connectors.CONFLUENCE, "conf-1"))
    assert [p.source_key for p in store.people.values()] == ["atlassian-cloud:acc-1"]


async def test_a_fallback_id_on_data_center_keeps_the_plain_key() -> None:
    store = _PeopleStore()
    await _link(store, _cloud_ticket_named_by({"key": "jdoe"}, Connectors.JIRA_DATA_CENTER, "dc-1"))
    assert [p.source_key for p in store.people.values()] == ["dc-1:jdoe"]


def test_a_fallback_id_key_is_outside_every_range_the_merge_job_reads() -> None:
    key = identity.local_source_key("jira-1", "jdoe")
    assert not key.startswith(("jira-1:", f"{ATLASSIAN_CLOUD}:", "~merged:"))
