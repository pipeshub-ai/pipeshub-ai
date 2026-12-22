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
from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, RecordRelations
from app.connectors.core.base.data_processor.record_people import person_links
from app.connectors.sources.demo import connector as demo_connector
from app.connectors.sources.demo.fields import header_fields
from app.connectors.sources.demo.fixture_loader import load_fixture
from app.connectors.sources.demo.ground_truth import expected_graph
from app.connectors.sources.demo.systems import ADDRESSED_TO, INVOLVED_IN
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceConnector,
)
from app.connectors.sources.zendesk.connector import (
    TICKET_STATE_CATEGORIES as ZENDESK_STATE_CATEGORIES,
)
from app.models.entities import (
    DeliveryStatus,
    MessageRecord,
    Priority,
    ProjectRecord,
    RecordType,
    Status,
)
from app.models.work_state import StateCategory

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
        self.relations: list[tuple[str, str, str]] = []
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
        self.relations.append((from_id, to_id, relation))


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
    # Read once: inside the generator the fixture was read again for every record it passed.
    default_ids = set(demo_connector.render_bodies(load_fixture()))
    volume_only = next(r for r in processor.records if r.external_record_id not in default_ids)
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


async def test_a_jira_ticket_carries_its_release_sprint_points_and_components(synced) -> None:
    _, processor, _ = synced
    shipped = _emitted(processor, "jira-flow-312")
    assert shipped.fix_versions == ["flow-engine 2026.04.28"]
    assert shipped.iterations == ["FLOW Sprint 14"]
    assert (shipped.story_points, shipped.components, shipped.labels) == (3.0, ["Field mapping"], ["customer-reported"])
    assert shipped.to_arango_record()["stateCategory"] == StateCategory.DONE.value
    carried_over = _emitted(processor, "jira-flow-351")
    assert carried_over.iterations == ["FLOW Sprint 15", "FLOW Sprint 14"]
    assert carried_over.fix_versions == ["flow-engine 2026.05.12"]
    assert carried_over.to_arango_record()["stateCategory"] == StateCategory.IN_PROGRESS.value


async def test_the_fixture_spans_two_releases_and_two_sprints(synced) -> None:
    _, processor, _ = synced
    tickets = [r for r in processor.records if r.record_type == RecordType.TICKET]
    assert {v for t in tickets for v in t.fix_versions or []} >= {"flow-engine 2026.04.28", "flow-engine 2026.05.12"}
    assert {v for t in tickets for v in t.iterations or []} >= {"FLOW Sprint 14", "FLOW Sprint 15"}


async def test_work_dropped_as_wont_do_is_cancelled_not_done(synced) -> None:
    _, processor, _ = synced
    dropped = [r for r in processor.records if r.to_arango_record().get("stateCategory") == StateCategory.CANCELLED.value]
    assert {r.external_record_id for r in dropped} >= {"jira-flow-320", "jira-flow-321"}
    assert all(r.source_status == "Won't Do" for r in dropped if r.external_record_id.startswith("jira-flow"))


async def test_a_github_issue_carries_its_milestone_and_labels(synced) -> None:
    _, processor, _ = synced
    issue = _emitted(processor, "gh-issue-711")
    assert (issue.milestone, issue.labels) == ("flow-engine 2026.04.28", ["bug"])


def test_a_dotted_header_value_is_read_whole() -> None:
    header = header_fields("**Status:** In progress. Renewal due · **Fix version:** flow-engine 2026.04.28 · **Story points:** 2.5")
    assert header == {"status": "In progress", "fix versions": "flow-engine 2026.04.28", "story points": "2.5"}


async def test_a_deal_carries_its_amount_close_date_and_outcome(synced) -> None:
    _, processor, _ = synced
    deal = _emitted(processor, "sf-deal-mm-001")
    assert (deal.amount, deal.close_date) == (9000.0, "2026-03-04")
    assert (deal.is_closed, deal.is_won) == (True, True)
    lost = next(r for r in processor.records if r.record_type == RecordType.DEAL and r.is_closed and not r.is_won)
    assert lost.amount is not None


def _day_ms(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), time(), tzinfo=UTC).timestamp() * 1000)


# (health, progress, state category, start, target, completed, lead) as Linear shows each project.
_PROJECTS = {
    "linear-project-keel": (
        DeliveryStatus.AT_RISK, 0.65, StateCategory.IN_PROGRESS, "2026-02-09", "2026-05-29", None,
        "priya.nair@acme-demo.example",
    ),
    "linear-project-dunning": (
        DeliveryStatus.ON_TRACK, 0.25, StateCategory.IN_PROGRESS, "2026-04-14", "2026-05-19", None,
        "fatima@acme-demo.example",
    ),
    "linear-project-flow-lag": (
        DeliveryStatus.OFF_TRACK, 0.2, StateCategory.IN_PROGRESS, "2026-04-13", "2026-04-28", None,
        "grace@acme-demo.example",
    ),
    "linear-project-flow-rename": (
        DeliveryStatus.ON_TRACK, 1.0, StateCategory.DONE, "2026-02-10", "2026-03-02", "2026-03-02",
        "grace@acme-demo.example",
    ),
}


async def test_the_demo_emits_linear_projects_with_their_health_progress_and_dates(synced) -> None:
    # "Which projects are at risk?" is answered from these fields; without
    # project records the demo could only answer it from text.
    _, processor, _ = synced
    projects = {r.external_record_id: r for r in processor.records if r.record_type == RecordType.PROJECT}
    assert set(projects) == set(_PROJECTS)
    for rid, (health, progress, category, start, target, completed, lead) in _PROJECTS.items():
        project = projects[rid]
        assert isinstance(project, ProjectRecord) and project.connector_name == Connectors.LINEAR, rid
        assert (project.health, project.progress, project.lead_email) == (health, progress, lead), rid
        assert project.to_arango_record()["stateCategory"] == category.value, rid
        assert (project.start_date, project.target_date) == (_day_ms(start), _day_ms(target)), rid
        assert project.completed_at == (_day_ms(completed) if completed else None), rid


async def test_each_project_links_to_its_work_items_as_linear_does(synced, fx) -> None:
    _, processor, _ = synced
    external = {r.id: r.external_record_id for r in processor.records}
    linked: dict[str, set[str]] = {}
    for from_id, to_id, relation in processor.relations:
        if relation == RecordRelations.LINKED_TO.value and external[from_id] in _PROJECTS:
            linked.setdefault(external[from_id], set()).add(external[to_id])
    assert set(linked) == set(_PROJECTS)
    assert linked["linear-project-keel"] == {
        f"jira-mig-{n}" for n in (1, 5, 8, 12, 14, 16, 20, 22, 27, 31, 33, 35, 38, 40, 42, 45, 47)
    }
    assert linked["linear-project-dunning"] == {"jira-pay-88", "jira-pay-89", "jira-pay-90", "jira-pay-103"}
    assert linked["linear-project-flow-lag"] == {"jira-flow-315", "jira-flow-351", "jira-flow-352"}
    assert linked["linear-project-flow-rename"] == {"jira-flow-309", "gh-issue-701"}


def test_a_project_names_its_lead_and_shows_its_latest_update(fx) -> None:
    truth = expected_graph(fx)
    assert ("linear-project-keel", "LEAD_BY", "priya-nair") in truth.person_edges
    body = demo_connector.render_bodies(fx)["linear-project-keel"]
    assert "**Lead:** Priya Nair" in body
    assert "## Project Update by Priya Nair\n*Created: 2026-04-28T16:00:00.000Z · Health: At risk*" in body


def _real_case_state_category(status: str) -> StateCategory | None:
    # Acme's org keeps Salesforce's default case statuses, where only Closed closes a case.
    return SalesforceConnector._case_state_category(SalesforceCase(Status=status, IsClosed=status == "Closed"))


async def test_a_case_takes_the_state_category_the_salesforce_connector_derives_from_is_closed(synced) -> None:
    _, processor, _ = synced
    cases = [r for r in processor.records if r.record_type == RecordType.CASE and r.source_status]
    shown = {r.source_status for r in cases}
    assert {"Working", "Escalated", "Closed"} <= shown
    for case in cases:
        assert case.to_arango_record()["stateCategory"] == _real_case_state_category(case.source_status).value, case.source_status
    working, escalated = _emitted(processor, "sf-case-halden-2008"), _emitted(processor, "sf-case-quarry-2004")
    assert (working.source_status, working.to_arango_record()["stateCategory"]) == ("Working", "open")
    assert (escalated.source_status, escalated.to_arango_record()["stateCategory"]) == ("Escalated", "open")


async def test_the_hand_written_sample_case_carries_its_status(synced) -> None:
    _, processor, _ = synced
    case = _emitted(processor, "sf-e0-vandelay-case")
    assert (case.source_status, case.to_arango_record()["stateCategory"]) == ("Closed", StateCategory.DONE.value)


# Acme's Zendesk custom statuses by the standard status category each sits in.
_ZENDESK_CUSTOM_CATEGORIES = {"approved": "solved", "resolved": "solved"}


async def test_a_zendesk_ticket_takes_its_state_category_from_its_status_category(synced, fx) -> None:
    # The Zendesk connector files a ticket under its status category, so an open
    # ticket is in progress there, not merely open.
    _, processor, _ = synced
    zendesk = {c["id"] for c in fx["containers"] if c["system"] == "ZENDESK"}
    tickets = [r for r in processor.records if r.external_record_group_id in zendesk and r.source_status]
    assert len(tickets) > 100
    for ticket in tickets:
        shown = ticket.source_status.lower()
        expected = ZENDESK_STATE_CATEGORIES[_ZENDESK_CUSTOM_CATEGORIES.get(shown, shown)]
        assert ticket.to_arango_record()["stateCategory"] == expected.value, (ticket.external_record_id, shown)
    opened = _emitted(processor, "zd-5149")
    assert (opened.source_status, opened.to_arango_record()["stateCategory"]) == ("Open", "in_progress")


async def test_a_status_the_source_system_defines_is_mapped_as_its_connector_maps_it(synced) -> None:
    _, processor, _ = synced
    # A Zendesk custom status sits in a status category, which is what the connector stores.
    approved = _emitted(processor, "sn-hr-1218")
    assert (approved.source_status, approved.status) == ("Approved", Status.RESOLVED)
    assert approved.to_arango_record()["stateCategory"] == StateCategory.DONE.value
    # A GitHub issue a pull request closed is closed as completed.
    closed = _emitted(processor, "gh-issue-207")
    assert (closed.source_status, closed.status) == ("Closed by #211", Status.DONE)
    assert closed.to_arango_record()["stateCategory"] == StateCategory.DONE.value


# (connector, container, type, status, state category, start, target, completed) of each release and iteration.
_WORK_PERIODS = {
    "jira-version-10412": (Connectors.JIRA, "jira-flow", RecordType.RELEASE, "Released", StateCategory.DONE,
                           "2026-04-06", "2026-04-28", "2026-04-28"),
    "jira-version-10413": (Connectors.JIRA, "jira-flow", RecordType.RELEASE, "Unreleased", StateCategory.NOT_STARTED,
                           "2026-04-29", "2026-05-12", None),
    "jira-sprint-114": (Connectors.JIRA, "jira-flow", RecordType.ITERATION, "closed", StateCategory.DONE,
                        "2026-04-13", "2026-04-24", "2026-04-24"),
    "jira-sprint-115": (Connectors.JIRA, "jira-flow", RecordType.ITERATION, "active", StateCategory.IN_PROGRESS,
                        "2026-04-27", "2026-05-08", None),
    "github-milestone-9120044": (Connectors.GITHUB, "gh-flow-engine", RecordType.RELEASE, "Released",
                                 StateCategory.DONE, None, "2026-04-28", "2026-04-28"),
    "linear-cycle-6f1c2a9e": (Connectors.LINEAR, "linear-eng", RecordType.ITERATION, "active",
                              StateCategory.IN_PROGRESS, "2026-04-27", "2026-05-11", None),
}


async def test_the_demo_emits_each_release_and_iteration_as_a_record_in_its_container(synced) -> None:
    _, processor, _ = synced
    periods = {
        r.external_record_id: r for r in processor.records
        if r.record_type in (RecordType.RELEASE, RecordType.ITERATION)
    }
    assert set(periods) == set(_WORK_PERIODS)
    for rid, (connector, container, kind, status, category, start, target, completed) in _WORK_PERIODS.items():
        record = periods[rid]
        assert isinstance(record, ProjectRecord), rid
        assert (record.connector_name, record.external_record_group_id, record.record_type) == (connector, container, kind)
        assert record.status == status, rid
        assert record.to_arango_record()["stateCategory"] == category.value, rid
        assert record.start_date == (_day_ms(start) if start else None), rid
        assert (record.target_date, record.completed_at) == (
            _day_ms(target), _day_ms(completed) if completed else None,
        ), rid
        assert record.parent_external_record_id is None, rid


async def test_every_release_and_sprint_a_flow_ticket_names_is_a_record_in_flow(synced) -> None:
    _, processor, _ = synced
    flow = [r for r in processor.records if r.external_record_group_id == "jira-flow"]
    named_releases = {v for r in flow if r.record_type == RecordType.TICKET for v in r.fix_versions or []}
    named_sprints = {v for r in flow if r.record_type == RecordType.TICKET for v in r.iterations or []}
    assert named_releases == {r.record_name for r in flow if r.record_type == RecordType.RELEASE}
    assert named_sprints == {r.record_name for r in flow if r.record_type == RecordType.ITERATION}


async def test_a_flow_ticket_names_its_sprints_iteration_records_by_id(synced) -> None:
    # A name can repeat across sprints; the id is the one each ITERATION record is stored under.
    _, processor, _ = synced
    assert _emitted(processor, "jira-flow-351").iteration_ids == ["jira-sprint-115", "jira-sprint-114"]
    sprints = {r.external_record_id: r.record_name for r in processor.records
               if r.record_type == RecordType.ITERATION and r.external_record_group_id == "jira-flow"}
    for ticket in (r for r in processor.records if r.record_type == RecordType.TICKET and r.iterations
                   and r.external_record_group_id == "jira-flow"):
        assert [sprints[i] for i in ticket.iteration_ids] == ticket.iterations, ticket.external_record_id


async def test_an_epics_stories_are_its_children(synced) -> None:
    # Jira stores an epic's stories as PARENT_CHILD edges from the epic.
    _, processor, _ = synced
    external = {r.id: r.external_record_id for r in processor.records}
    children: dict[str, set[str]] = {}
    for from_id, to_id, relation in processor.relations:
        if relation == RecordRelations.PARENT_CHILD.value:
            children.setdefault(external[from_id], set()).add(external[to_id])
    assert children["jira-mig-1"] == {
        f"jira-mig-{n}" for n in (5, 8, 12, 14, 16, 20, 22, 27, 31, 33, 35, 38, 40, 42, 45, 47)
    }
    assert children["jira-flow-310"] == {f"jira-flow-{n}" for n in (315, 318, 320, 351, 352)}
    assert all(
        external[to_id] not in _WORK_PERIODS and external[from_id] not in _WORK_PERIODS
        for from_id, to_id, relation in processor.relations if relation == RecordRelations.PARENT_CHILD.value
    ), "a release or iteration is never a parent or a child"


async def test_a_release_streams_its_page(synced) -> None:
    connector, processor, _ = synced
    response = await connector.stream_record(_emitted(processor, "jira-version-10413"))
    body = b"".join([chunk async for chunk in response.body_iterator]).decode()
    assert body.startswith("# flow-engine 2026.05.12")
    assert "**Type:** Version" in body and "**Status:** Unreleased" in body


async def test_the_default_company_shows_each_capability_a_first_sync_is_asked_about() -> None:
    # The small company a first sync loads still holds a project with its work across state categories, assignees,
    # a release and a sprint, outside people and companies, and a record only a committee reads.
    _, processor = await _sync_with_options(None)
    records = processor.records
    tickets = [r for r in records if r.record_type == RecordType.TICKET]
    states = {r.to_arango_record().get("stateCategory") for r in tickets}
    assert {StateCategory.NOT_STARTED.value, StateCategory.IN_PROGRESS.value, StateCategory.DONE.value} <= states
    assert len({r.assignee_email for r in tickets if getattr(r, "assignee_email", None)}) >= 3
    assert {v for t in tickets for v in t.fix_versions or []} and {v for t in tickets for v in t.iterations or []}
    assert {RecordType.PROJECT, RecordType.RELEASE, RecordType.ITERATION} <= {r.record_type for r in records}
    fx = load_fixture()
    ids = {r["id"] for r in fx["records"]} | {t["id"] for t in fx.get("threads", [])}
    assert [rel["to"] for r in fx["records"] for rel in r.get("relations") or [] if rel["to"] not in ids] == []
    assert any(p.get("kind") == "external" for p in fx["people"]) and fx["organizations"]
    groups = {g["id"]: g for g in fx["groups"]}
    containers = {c["id"]: c for c in fx["containers"]}
    assert any(not groups[r.get("group") or containers[r["container"]]["group"]].get("installer_joins") for r in fx["records"])
