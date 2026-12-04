"""The demo sync names people and accounts the way the real connectors do.

Runs ``DemoConnector.run_sync`` over the full test company (the bundled fixture
with its ``acme-corp.d`` and ``acme-corp.volume.d`` extensions) against a recording processor and data store, then
reads each emitted record back through ``record_people.person_links`` (the
same extractor production uses) and checks the result against
``expected_graph``: every expected person link is on the record's own fields,
and nothing else is, except mail recipients outside the org, which
``record_people`` deliberately drops.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, RecordRelations
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.sources.demo import connector as demo_connector
from app.connectors.sources.demo.fixture_loader import load_fixture
from app.connectors.sources.demo.ground_truth import expected_graph
from app.connectors.sources.demo.systems import ADDRESSED_TO, INVOLVED_IN
from app.models.entities import MessageRecord, Priority, RecordType, Status

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.models.entities import AppUser, Record, RecordGroup

ORG_ID = "org-demo"
CONNECTOR_ID = "demo-1"


class RecordingProcessor:
    """What the demo sync hands the entity processor, kept for inspection."""

    def __init__(self) -> None:
        self.org_id = ORG_ID
        self.app_users: list[AppUser] = []
        self.record_groups: list[RecordGroup] = []
        self.records: list[Record] = []
        # What the graph already holds from earlier syncs, beyond this run's writes.
        self.stored_records: list[dict] = []
        self.stored_groups: list[dict] = []
        self.deleted_records: list[str] = []
        self.deleted_groups: list[str] = []
        self.listing_fails = False

    async def get_nodes_by_filters(
        self, collection: str, filters: dict, return_fields: list[str] | None = None, *, raise_on_error: bool = False,
    ) -> list[dict]:
        assert filters == {"connectorId": CONNECTOR_ID} and raise_on_error
        if self.listing_fails:
            raise ConnectionError("graph down")
        if collection == CollectionNames.RECORDS.value:
            written = [{"_key": r.id, "externalRecordId": r.external_record_id} for r in self.records]
            return [n for n in self.stored_records + written if n["_key"] not in self.deleted_records]
        assert collection == CollectionNames.RECORD_GROUPS.value
        written = [{"externalGroupId": g.external_group_id} for g in self.record_groups]
        return [n for n in self.stored_groups + written if n["externalGroupId"] not in self.deleted_groups]

    async def on_records_deleted_cascade(self, record_ids: list[str], connector_id: str, **kwargs: Any) -> dict:  # noqa: ANN401
        assert connector_id == CONNECTOR_ID and kwargs["cascade_children"] is False
        self.deleted_records.extend(record_ids)
        return {"success": True}

    async def on_record_group_deleted(self, external_group_id: str, connector_id: str) -> bool:
        assert connector_id == CONNECTOR_ID
        self.deleted_groups.append(external_group_id)
        return True

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None,
    ) -> list[SimpleNamespace]:
        held = [
            SimpleNamespace(id=n["_key"], external_record_id=n["externalRecordId"])
            for n in self.stored_records if n.get("group") == external_group_id
        ]
        start = next((i + 1 for i, r in enumerate(held) if r.id == after_key), 0) if after_key else 0
        return held[start:start + limit]

    async def get_user_by_email(self, email: str) -> object:
        return SimpleNamespace(is_active=True, email=email)

    async def get_user_by_user_id(self, user_id: str) -> None:
        return None

    async def on_new_app_users(self, users: list[AppUser]) -> None:
        self.app_users.extend(users)

    async def on_new_user_groups(self, memberships: list) -> None:
        return None

    async def on_new_record_groups(self, batch: list) -> None:
        # As the processor does: a group keeps the id it was first stored under.
        stored = {g.external_group_id: g.id for g in self.record_groups}
        for group, _ in batch:
            group.id = stored.get(group.external_group_id) or str(uuid.uuid4())
            self.record_groups.append(group)

    async def on_new_records(self, batch: list) -> None:
        self.records.extend(record for record, _ in batch)

    async def get_record_by_external_id(self, connector_id: str, external_id: str) -> Record | None:
        return next((r for r in self.records if r.external_record_id == external_id), None)

    async def create_record_relation(self, from_id: str, to_id: str, relation: str) -> None:
        assert relation in {r.value for r in RecordRelations}


class RecordingGraph:
    """The graph calls the sync makes directly, as the Salesforce connector does."""

    def __init__(self) -> None:
        self.orgs: dict[str, dict] = {}
        self.edges: dict[str, list[dict]] = {}
        self.deleted: list[tuple] = []

    async def get_all_orgs(self, is_external: bool | None = None, *, raise_on_error: bool = False) -> list[dict]:
        return list(self.orgs.values())

    async def batch_upsert_orgs(self, orgs: list[dict]) -> None:
        for org in orgs:
            self.orgs[org["_key"]] = org

    async def batch_create_edges(self, edges: list[dict], collection: str) -> None:
        self.edges.setdefault(collection, []).extend(edges)

    async def delete_edges_from(self, from_id: str, from_collection: str, collection: str) -> None:
        self.deleted.append(("from", from_id, collection))
        self.edges[collection] = [e for e in self.edges.get(collection, []) if e["from_id"] != from_id]

    async def delete_edges_to(self, to_id: str, to_collection: str, collection: str) -> None:
        self.deleted.append(("to", to_id, collection))
        self.edges[collection] = [e for e in self.edges.get(collection, []) if e["to_id"] != to_id]


class RecordingStore:
    def __init__(self) -> None:
        self.graph = RecordingGraph()

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[RecordingGraph]:
        yield self.graph


async def _sync(fx: dict[str, Any] | None = None) -> tuple[demo_connector.DemoConnector, RecordingProcessor, RecordingStore]:
    processor, store = RecordingProcessor(), RecordingStore()
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, store, MagicMock(), CONNECTOR_ID,
    )
    if fx is not None:
        connector._fixture = fx
        connector._bodies = demo_connector.render_bodies(fx)
    await connector.run_sync()
    return connector, processor, store


@pytest.fixture(scope="module")
def fx() -> dict[str, Any]:
    return load_fixture(volume=True)


@pytest.fixture
async def synced(fx) -> tuple[demo_connector.DemoConnector, RecordingProcessor, RecordingStore]:
    return await _sync(fx)


def _person_of(fx: dict[str, Any]) -> dict[str, str]:
    """Person id by every handle a record field uses: the fixture id (the source user id) and the email."""
    handles: dict[str, str] = {}
    for p in fx["people"]:
        handles[p["id"]] = p["id"]
        handles[p["email"].lower()] = p["id"]
    return handles


def _emitted_people(records: list[Record], fx: dict[str, Any]) -> set[tuple[str, str, str]]:
    who = _person_of(fx)
    emitted: set[tuple[str, str, str]] = set()
    for record in records:
        for link in person_links(record):
            handle = link.source_id or (link.email or "").lower()
            if not handle:
                continue  # an empty role (a ticket nobody is assigned to); record_people skips it too
            emitted.add((record.external_record_id, link.edge_type.value, who[handle]))
        if isinstance(record, MessageRecord):
            emitted.update(
                (record.external_record_id, INVOLVED_IN, who[sid]) for sid in record.involved_user_source_ids or []
            )
    return emitted


async def test_every_person_link_the_fixture_implies_is_on_the_record(synced, fx) -> None:
    _, processor, _ = synced
    truth = expected_graph(fx)
    emitted = _emitted_people(processor.records, fx)

    assert truth.person_edges - emitted == set()
    # record_people drops these: an outside recipient gets no person node.
    extra = emitted - truth.person_edges
    assert all(edge == ADDRESSED_TO and pid not in truth.members for _, edge, pid in extra), sorted(extra)


async def test_the_sample_covers_every_role_of_every_new_system(fx) -> None:
    truth = expected_graph(fx)
    by_record = {(rid, edge) for rid, edge, _ in truth.person_edges}
    assert {
        ("confluence-e0-ledger-adr", "AUTHORED_BY"), ("confluence-e0-ledger-adr", "LAST_MODIFIED_BY"),
        ("gmail-e0-vandelay-renewal", "AUTHORED_BY"), ("gmail-e0-vandelay-renewal", "ADDRESSED_TO"),
        ("sf-e0-vandelay-renewal", "OWNED_BY"),
        ("sf-e0-vandelay-case", "CREATED_BY"), ("sf-e0-vandelay-case", "ASSIGNED_TO"),
        ("sf-e0-vandelay-case", "REPORTED_BY"),
        ("kb-e0-export-faq", "CREATED_BY"),
        ("gh-pr-e0-export-batch", "REVIEWED_BY"), ("gh-pr-e0-export-batch", "ASSIGNED_TO"),
        ("jira-e0-sup-140", "REPORTED_BY"), ("jira-e0-sup-140", "ASSIGNED_TO"),
        ("drive-e0-export-rollout", "OWNED_BY"), ("drive-e0-export-rollout", "LAST_MODIFIED_BY"),
    } <= by_record
    # The external contact reaches the graph as the case's reporter, not as a mail recipient.
    assert ("sf-e0-vandelay-case", "REPORTED_BY", "gina") in truth.person_edges
    assert ("gmail-e0-vandelay-renewal", "ADDRESSED_TO", "gina") not in truth.person_edges
    assert "gina" in truth.external_people
    assert {("sf-e0-vandelay-renewal", "vandelay"), ("sf-e0-vandelay-case", "vandelay")} <= truth.account_links
    assert "vandelay" in truth.organizations
    assert ("confluence-e0-ledger-adr", "initech") in truth.mentioned_organizations


async def test_external_people_are_never_app_users(synced, fx) -> None:
    _, processor, _ = synced
    externals = {p["email"] for p in fx["people"] if p.get("kind") == "external"}
    members = {p["email"] for p in fx["people"] if p.get("kind", "member") == "member"}
    synced_emails = {u.email for u in processor.app_users}
    assert externals and not externals & synced_emails
    assert members <= synced_emails


async def test_a_servicenow_record_names_nobody(synced, fx) -> None:
    # The real ServiceNow connector syncs knowledge articles and puts no people on them.
    _, processor, _ = synced
    servicenow = [r for r in processor.records if r.connector_name == Connectors.SERVICENOW]
    assert servicenow
    assert not [link for r in servicenow for link in person_links(r) if link.email or link.source_id]


async def test_a_zendesk_ticket_names_its_requester_assignee_and_submitter(synced, fx) -> None:
    # As zendesk/connector.py fills a ticket: requester -> reporter, assignee, submitter -> creator.
    _, processor, _ = synced
    ticket = next(r for r in processor.records if r.external_record_id == "sn-4497")
    assert ticket.connector_name == Connectors.ZENDESK
    assert ticket.record_type == RecordType.TICKET
    assert (ticket.reporter_email, ticket.reporter_source_id) == ("victor.alvarez@globex.example", "victor")
    assert (ticket.assignee_email, ticket.assignee_source_id) == ("lucas@acme-demo.example", ["lucas"])
    assert ticket.creator_email == "lucas@acme-demo.example"
    assert {
        ("sn-4497", "REPORTED_BY", "victor"), ("sn-4497", "ASSIGNED_TO", "lucas"), ("sn-4497", "CREATED_BY", "lucas"),
    } <= expected_graph(fx).person_edges


def test_a_zendesk_ticket_body_names_nobody_in_its_header(fx) -> None:
    # Zendesk content is the description and public comments; requester and assignee are fields.
    rec = next(r for r in fx["records"] if r["id"] == "sn-4497")
    header = _body(fx, "sn-4497").replace(rec["body"].rstrip(), "")
    assert "**System:** Zendesk" in header
    assert "Lucas" not in header and "Victor" not in header


async def test_crm_accounts_become_external_organisations_linked_to_their_record_group(synced, fx) -> None:
    _, processor, store = synced
    truth = expected_graph(fx)
    names = {o["id"]: o["name"] for o in fx["organizations"]}
    orgs_by_name = {o["name"]: o for o in store.graph.orgs.values()}
    assert set(orgs_by_name) == {names[o] for o in truth.organizations}
    assert all(o["isExternal"] is True and o["parentOrgId"] == ORG_ID for o in orgs_by_name.values())

    groups = {g.external_group_id: g for g in processor.record_groups}
    deal_of = {(e["from_id"], e["to_id"]) for e in store.graph.edges[CollectionNames.DEAL_OF.value]}
    assert deal_of == {
        (groups[container].id, orgs_by_name[names[org]]["_key"]) for container, org in truth.account_groups
    }
    prospects = store.graph.edges[CollectionNames.PROSPECT.value]
    assert {(e["from_id"], e["to_id"]) for e in prospects} == {
        (ORG_ID, orgs_by_name[names[org]]["_key"]) for org in truth.organizations
    }

    by_id = {r.external_record_id: r for r in processor.records}
    for record_id, org in truth.account_links:
        record = by_id[record_id]
        assert record.record_type in {RecordType.DEAL, RecordType.CASE}
        assert (record.record_group_id, orgs_by_name[names[org]]["_key"]) in deal_of


async def test_a_resync_keeps_each_account_organisation_and_its_single_link(fx) -> None:
    connector, processor, store = await _sync(fx)
    keys = set(store.graph.orgs)
    await connector.run_sync()
    assert set(store.graph.orgs) == keys
    deal_of = store.graph.edges[CollectionNames.DEAL_OF.value]
    assert len(deal_of) == len({(e["from_id"], e["to_id"]) for e in deal_of}) == len(expected_graph(fx).account_groups)


def _config_service(sync: dict[str, Any] | None) -> MagicMock:
    service = MagicMock()

    async def get_config(key: str, *args: Any, **kwargs: Any) -> dict[str, Any] | None:  # noqa: ANN401
        assert key == f"/services/connectors/{CONNECTOR_ID}/config"
        return None if sync is None else {"sync": sync}

    service.get_config = get_config
    return service


async def _sync_with_options(sync: dict[str, Any] | None) -> tuple[demo_connector.DemoConnector, RecordingProcessor]:
    processor = RecordingProcessor()
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, RecordingStore(), _config_service(sync), CONNECTOR_ID,
    )
    await connector.run_sync()
    return connector, processor


def _stored_count(fx: dict[str, Any]) -> int:
    threads = {t["id"] for t in fx.get("threads", [])}
    return len(threads) + sum(1 for r in fx["records"] if r.get("thread") not in threads)


@pytest.mark.parametrize("sync", [None, {}, {"customValues": {}}, {"customValues": {demo_connector.FULL_TEST_COMPANY_FIELD: "false"}}])
async def test_a_first_sync_loads_only_the_small_company(sync) -> None:
    _, processor = await _sync_with_options(sync)
    assert len(processor.records) == _stored_count(load_fixture())
    assert len(processor.records) < _stored_count(load_fixture(volume=True))


@pytest.mark.parametrize("sync", [
    {demo_connector.FULL_TEST_COMPANY_FIELD: True},
    {"customValues": {demo_connector.FULL_TEST_COMPANY_FIELD: "true"}},
    {"values": {demo_connector.FULL_TEST_COMPANY_FIELD: "true"}},
])
async def test_the_full_test_company_option_loads_the_volume_slices(sync) -> None:
    _, processor = await _sync_with_options(sync)
    assert len(processor.records) == _stored_count(load_fixture(volume=True))


async def test_a_config_that_cannot_be_read_loads_the_small_company() -> None:
    service = MagicMock()

    async def get_config(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        raise ConnectionError("store down")

    service.get_config = get_config
    processor = RecordingProcessor()
    connector = demo_connector.DemoConnector(logging.getLogger("demo-coverage"), processor, RecordingStore(), service, CONNECTOR_ID)
    await connector.run_sync()
    assert len(processor.records) == _stored_count(load_fixture())


async def test_turning_the_option_off_reloads_the_small_company_and_keeps_volume_records_readable() -> None:
    sync: dict[str, Any] = {demo_connector.FULL_TEST_COMPANY_FIELD: "true"}
    connector, processor = await _sync_with_options(sync)
    volume_only = next(r for r in processor.records if r.external_record_id not in demo_connector.render_bodies(load_fixture()))
    sync[demo_connector.FULL_TEST_COMPANY_FIELD] = "false"
    processor.records.clear()
    await connector.run_sync()
    assert len(processor.records) == _stored_count(load_fixture())
    response = await connector.stream_record(volume_only)
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert body


async def test_a_sync_removes_the_records_and_containers_the_fixture_renamed() -> None:
    # An install that synced an older fixture keeps those ids; nothing could open them any more.
    processor = RecordingProcessor()
    processor.stored_records = [
        {"_key": "old-1", "externalRecordId": "retired-document", "group": "retired-repository"},
        {"_key": "old-2", "externalRecordId": "retired-agreement"},
    ]
    processor.stored_groups = [{"externalGroupId": "retired-repository"}]
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, RecordingStore(), _config_service(None), CONNECTOR_ID,
    )
    await connector.run_sync()
    assert sorted(processor.deleted_records) == ["old-1", "old-2"]
    assert processor.deleted_groups == ["retired-repository"]


async def test_a_sync_keeps_what_the_full_test_company_synced_while_the_option_is_off() -> None:
    volume = load_fixture(volume=True)
    default_ids = set(demo_connector.render_bodies(load_fixture()))
    volume_only = next(i for i in demo_connector.render_bodies(volume) if i not in default_ids)
    default_groups = {c["id"] for c in load_fixture()["containers"]}
    volume_group = next(c["id"] for c in volume["containers"] if c["id"] not in default_groups)
    processor = RecordingProcessor()
    processor.stored_records = [{"_key": "v-1", "externalRecordId": volume_only}]
    processor.stored_groups = [{"externalGroupId": volume_group}]
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, RecordingStore(), _config_service(None), CONNECTOR_ID,
    )
    await connector.run_sync()
    assert processor.deleted_records == [] and processor.deleted_groups == []


async def test_a_retired_container_that_still_holds_a_current_record_is_kept() -> None:
    current = next(iter(demo_connector.render_bodies(load_fixture())))
    processor = RecordingProcessor()
    processor.stored_records = [{"_key": "cur", "externalRecordId": current, "group": "retired-repository"}]
    processor.stored_groups = [{"externalGroupId": "retired-repository"}]
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, RecordingStore(), _config_service(None), CONNECTOR_ID,
    )
    await connector.run_sync()
    assert processor.deleted_groups == []


async def test_a_sync_whose_listing_fails_removes_nothing_and_still_completes() -> None:
    processor = RecordingProcessor()
    processor.stored_records = [{"_key": "old-1", "externalRecordId": "retired-document"}]
    processor.listing_fails = True
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-coverage"), processor, RecordingStore(), _config_service(None), CONNECTOR_ID,
    )
    await connector.run_sync()
    assert processor.deleted_records == [] and len(processor.records) == _stored_count(load_fixture())


def _body(fx: dict[str, Any], record_id: str) -> str:
    return demo_connector.render_bodies(fx)[record_id]


def test_a_drive_document_header_does_not_print_an_author_line(fx) -> None:
    # A document's own text may name its author; the header the demo adds must not.
    drive = {c["id"] for c in fx["containers"] if c["system"] == "DRIVE"}
    documents = [r for r in fx["records"] if r.get("container") in drive]
    assert {"drive-e0-export-rollout"} < {r["id"] for r in documents}
    bodies = demo_connector.render_bodies(fx)
    for rec in documents:
        assert "**Author:**" not in bodies[rec["id"]].replace(rec["body"].rstrip(), ""), rec["id"]


def test_a_mail_shows_its_from_to_and_cc_headers(fx) -> None:
    body = _body(fx, "gmail-e0-vandelay-renewal")
    assert "**From:** Omar Haddad <omar@acme-demo.example>" in body
    assert "**To:** Gina Moretti <gina.moretti@vandelay.example>" in body
    assert "**Cc:** Lena Fischer <lena@acme-demo.example>" in body


def test_a_jira_ticket_shows_its_reporter_and_assignee(fx) -> None:
    body = _body(fx, "jira-e0-sup-140")
    assert "**Reporter:** Bob Okafor" in body
    assert "**Assignee:** Priya Natarajan" in body


def test_a_pull_request_shows_its_author_and_reviewers(fx) -> None:
    body = _body(fx, "gh-pr-e0-export-batch")
    assert "**Author:** Priya Natarajan" in body
    assert "**Reviewers:** Dana Okafor, Marcus Webb" in body


def test_golden_answers_still_appear_in_the_records_they_cite(fx) -> None:
    # The golden questions' required names and figures must stay in the text of
    # the records they cite, whatever the per-system header now shows.
    bodies = demo_connector.render_bodies(fx)
    questions = list(fx["questions"]) + [q for qs in fx["pack_questions"].values() for q in qs]
    for q in questions:
        cited = [*q.get("must_cite", []), *q.get("must_cite_any_of", []), *q.get("stretch_cite_any_of", [])]
        text = "\n".join(bodies[r] for r in cited if r in bodies).lower()
        missing = [t for t in q.get("answer_must_mention", []) if t.lower() not in text]
        assert not missing, (q["id"], missing)


# -- structured fields, filled the way the real connectors fill them


def _emitted(processor: RecordingProcessor, external_id: str) -> Record:
    return next(r for r in processor.records if r.external_record_id == external_id)


async def test_a_ticket_carries_its_status_priority_and_resolved_date(synced) -> None:
    # Real ticket connectors set these fields from the API; the record-query
    # engine filters on them, so the demo must set them too, not leave them in text.
    _, processor, _ = synced
    ticket = _emitted(processor, "zd-5007")
    assert ticket.status == Status.RESOLVED and ticket.source_status == "Solved"
    assert ticket.priority == Priority.MEDIUM
    assert ticket.resolved_at == 1770940800000  # 2026-02-13, midnight UTC
    escalation = _emitted(processor, "jira-int-101")
    assert (escalation.status, escalation.source_status) == (Status.DONE, "Done")
    case = _emitted(processor, "sf-case-quarry-2001")
    assert (case.status, case.resolved_at) == (Status.CLOSED, 1770940800000)


async def test_an_open_ticket_has_no_resolved_date(synced) -> None:
    _, processor, _ = synced
    ticket = _emitted(processor, "zd-5149")
    assert ticket.status == Status.OPEN and ticket.resolved_at is None


async def test_a_deal_carries_its_amount_close_date_and_outcome(synced) -> None:
    _, processor, _ = synced
    deal = _emitted(processor, "sf-deal-mm-001")
    assert (deal.amount, deal.close_date) == (9000.0, "2026-03-04")
    assert (deal.is_closed, deal.is_won) == (True, True)
    lost = next(r for r in processor.records if r.record_type == RecordType.DEAL and r.is_closed and not r.is_won)
    assert lost.amount is not None
