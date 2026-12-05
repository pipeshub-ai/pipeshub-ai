"""HubSpot personal connector against a fake HubSpot data source: what a sync writes, and for whom."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.sources.hubspot import connector as connector_module
from app.connectors.sources.hubspot.connector import HubSpotAuthError, HubSpotConnector
from app.models.entities import (
    CommentRecord,
    DealRecord,
    FileRecord,
    MailRecord,
    MeetingRecord,
    ProductRecord,
    RecordType,
    TicketRecord,
    WebpageRecord,
)
from app.sources.client.hubspot.hubspot import HubSpotClient, HubSpotResponse
from app.sources.client.resilience import ResiliencePolicy

CONNECTOR_ID = "hubspot-1"
T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 11, 2, tzinfo=timezone.utc)


def _obj(object_id: str, updated: datetime = T0, **props: object) -> dict:
    stamp = updated.isoformat().replace("+00:00", "Z")
    return {"id": object_id, "created_at": T0, "updated_at": updated, "archived": False,
            "properties": {"hs_lastmodifieddate": stamp, **props}}


class FakeHubSpot:
    """The HubSpotDataSource methods the connector calls, answering from in-memory data."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.failures: dict[str, list[HubSpotResponse]] = {}
        self.users = [
            {"id": "1", "email": "Admin@Acme.com", "super_admin": True},
            {"id": "2", "email": "rep@acme.com", "super_admin": False, "role_id": "r1"},
            {"id": "3", "email": "teammate@acme.com", "super_admin": False},
        ]
        self.owners = [
            {"id": "101", "user_id": "2", "email": "rep@acme.com", "first_name": "Rita", "last_name": "Rep"},
            {"id": "102", "user_id": "1", "email": "admin@acme.com", "first_name": "Ada", "last_name": None},
        ]
        self.archived_owners = [{"id": "103", "user_id": None, "user_id_including_inactive": "9", "archived": True}]
        self.teams = [{"id": "t1", "name": "West", "user_ids": ["2"], "secondary_user_ids": ["3"]}]
        # Only Enterprise accounts have roles; the default fake answers as the others do.
        self.roles: list[dict] | None = None
        self.objects: dict[str, list[dict]] = {
            "deals": [
                _obj("11", dealname="Fleet rollout", amount="48000", dealstage="s1", pipeline="default",
                     hubspot_owner_id="101", hs_all_team_ids="t1", description="<p>Wants <b>ETA</b> tracking</p>"),
                _obj("12", dealname="Unassigned deal"),
            ],
            "tickets": [_obj("21", subject="Login broken", hs_pipeline="0", hs_pipeline_stage="1",
                             hs_ticket_priority="HIGH", hubspot_owner_id="101", hs_shared_user_ids="3")],
            "tasks": [],
            "meetings": [],
            "notes": [],
            "calls": [],
            "emails": [],
            "contacts": [],
            "companies": [],
            "products": [],
        }
        self.archived: dict[str, list[dict]] = {}
        self.links = {("deals", "companies"): {"11": ["501"]}, ("deals", "contacts"): {"11": ["601"]},
                      ("tickets", "deals"): {"21": ["11"]}}
        self.details = {"companies": {"501": {"name": "Northwind", "domain": "northwind.example"}},
                        "contacts": {"601": {"firstname": "Maya", "lastname": "Chen", "email": "maya@northwind.example"}}}
        self.files = [{"id": "7", "name": "spec", "extension": "pdf", "size": 10, "created_at": T0, "updated_at": T0,
                       "archived": False, "file_md5": "abc123"}]

    def _answer(self, method: str, data: object) -> HubSpotResponse:
        queue = self.failures.get(method)
        if queue:
            return queue.pop(0)
        return HubSpotResponse(success=True, data=data)

    def _page(self, method: str, items: list, limit: int, after: str | None) -> HubSpotResponse:
        start = int(after or 0)
        page = {"results": items[start:start + limit]}
        if start + limit < len(items):
            page["paging"] = {"next": {"after": str(start + limit)}}
        return self._answer(method, page)

    def __getattr__(self, method: str):  # noqa: ANN204 - records every call by name
        handler = getattr(self, f"_{method}")

        async def call(*args: object, **kwargs: object) -> HubSpotResponse:
            self.calls.append((method, args, kwargs))
            return handler(*args, **kwargs)
        return call

    def _get_account_details(self) -> HubSpotResponse:
        return self._answer("get_account_details", {"portalId": 248, "uiDomain": "app-eu1.hubspot.com"})

    def _list_owners(self, limit: int = 100, after: str | None = None, archived: bool = False) -> HubSpotResponse:
        return self._page("list_owners", self.archived_owners if archived else self.owners, limit, after)

    def _list_users(self, limit: int = 100, after: str | None = None) -> HubSpotResponse:
        return self._page("list_users", self.users, limit, after)

    def _list_teams(self) -> HubSpotResponse:
        return self._answer("list_teams", {"results": self.teams})

    def _list_roles(self) -> HubSpotResponse:
        if self.roles is None:
            return HubSpotResponse(success=False, status_code=400, category="VALIDATION_ERROR",
                                   error="VALIDATION_ERROR: Account doesn't have access to roles. (HTTP 400)")
        return self._answer("list_roles", {"results": self.roles})

    def _list_pipelines(self, object_type: str) -> HubSpotResponse:
        stages = {"deals": [{"id": "s1", "label": "Qualified", "metadata": {}}],
                  "tickets": [{"id": "1", "label": "New", "metadata": {"ticketState": "OPEN"}}]}[object_type]
        return self._answer("list_pipelines", {"results": [{"id": "default" if object_type == "deals" else "0",
                                                            "label": "Sales", "stages": stages}]})

    def _list_objects(self, object_type: str, limit: int = 100, after: str | None = None,
                      properties: list | None = None, archived: bool = False) -> HubSpotResponse:
        items = self.archived.get(object_type, []) if archived else self.objects.get(object_type, [])
        return self._page("list_objects", items, limit, after)

    def _search_objects(self, object_type: str, filter_groups: list, sorts: list, properties: list,
                        limit: int, after: str | None) -> HubSpotResponse:
        def matches(props: dict, condition: dict) -> bool:
            # Like HubSpot: an object without the filtered property never matches.
            value = props.get(condition["propertyName"])
            if condition["operator"] == "GTE":
                since = datetime.fromtimestamp(int(condition["value"]) / 1000, tz=timezone.utc)
                return bool(value) and datetime.fromisoformat(value) >= since
            assert condition["operator"] == "IN"
            return bool(set(str(value or "").split(";")) & set(condition["values"]))
        items = [o for o in self.objects[object_type]
                 if any(all(matches(o["properties"], c) for c in group["filters"]) for group in filter_groups)]
        return self._page("search_objects", items, limit, after)

    def _batch_read_associations(self, from_type: str, to_type: str, ids: list[str]) -> HubSpotResponse:
        links = self.links.get((from_type, to_type), {})
        results = [{"_from": {"id": i}, "to": [{"to_object_id": t} for t in links[i]]} for i in ids if i in links]
        return self._answer("batch_read_associations", {"results": results})

    def _batch_read_objects(self, object_type: str, ids: list[str], properties: list) -> HubSpotResponse:
        found = self.details.get(object_type, {})
        return self._answer("batch_read_objects", {"results": [{"id": i, "properties": found[i]} for i in ids if i in found]})

    def _search_files(self, limit: int, after: str | None = None, updated_at_gte: datetime | None = None,
                      sort: list | None = None) -> HubSpotResponse:
        items = [f for f in self.files if updated_at_gte is None or f["updated_at"] >= updated_at_gte]
        return self._page("search_files", items, limit, after)

    def _get_object(self, object_type: str, object_id: str, properties: list) -> HubSpotResponse:
        for obj in self.objects[object_type]:
            if obj["id"] == object_id:
                return self._answer("get_object", obj)
        return HubSpotResponse(success=False, status_code=404, category="OBJECT_NOT_FOUND",
                               error="OBJECT_NOT_FOUND: Object not found (HTTP 404)")

    def _get_file_signed_url(self, file_id: str, expiration_seconds: int) -> HubSpotResponse:
        return self._answer("get_file_signed_url", {"url": "https://cdn.example/signed?token=secret"})


def _memory_sync_point() -> MagicMock:
    store: dict = {}

    async def read(key: str) -> dict:
        return dict(store.get(key) or {})

    async def update(key: str, data: dict) -> None:
        # Like the real store: a read returns the store's own timestamps as well.
        store[key] = {**data, "createdAtTimestamp": 1, "updatedAtTimestamp": 2}

    sync_point = MagicMock()
    sync_point.store = store
    sync_point.read_sync_point = AsyncMock(side_effect=read)
    sync_point.update_sync_point = AsyncMock(side_effect=update)
    return sync_point


@pytest.fixture
def hubspot() -> FakeHubSpot:
    return FakeHubSpot()


def _connector(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch, *, creator: str | None = "admin@acme.com",
               auth_type: str = "API_TOKEN", stored: set[str] | None = None) -> HubSpotConnector:
    """``creator`` is the PipesHub email of whoever set the connector up; ``stored`` the records already synced."""
    processor = MagicMock()
    processor.org_id = "org-1"
    for name in ("on_new_record_groups", "on_new_records", "delete_record_by_external_id", "reindex_existing_records",
                 "withdraw_app_user_access"):
        setattr(processor, name, AsyncMock(return_value=None))
    stored = stored if stored is not None else set()
    processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda connector_id, external_id, raise_on_error=False: MagicMock() if external_id in stored else None)
    processor.get_all_app_users = AsyncMock(return_value=[MagicMock(email=creator)])
    processor.get_records_by_record_type = AsyncMock(side_effect=lambda connector_id, record_type: [
        MagicMock(external_record_id=e) for e in sorted(stored) if e.startswith("file:")])
    connector = HubSpotConnector(MagicMock(), processor, MagicMock(), AsyncMock(), CONNECTOR_ID, "personal", "user-1")

    async def load_creator_email(raise_on_error: bool = False) -> None:
        connector.creator_email = creator
    connector._load_creator_email = AsyncMock(side_effect=load_creator_email)
    connector.ensure_creator_user_app_relation = AsyncMock()
    connector.withdraw_app_users_except_creator = AsyncMock()

    async def rebuild() -> None:
        connector._client = HubSpotClient.build_with_token("pat-secret", auth_type=auth_type, refresh_token="refresh-secret")
        connector._data_source = hubspot

    connector._rebuild_client = AsyncMock(side_effect=rebuild)
    connector.records_sync_point = _memory_sync_point()
    connector._resilience = ResiliencePolicy(max_retries=2, base_delay=0.0)
    connector._resilience_loaded = True
    connector.notify = AsyncMock()
    filters = MagicMock()
    filters.is_enabled = MagicMock(side_effect=lambda key, default=True: default)
    monkeypatch.setattr(connector_module, "load_connector_filters", AsyncMock(return_value=(filters, None)))
    return connector


def _written(connector: HubSpotConnector) -> dict[str, tuple]:
    out = {}
    for call in connector.data_entities_processor.on_new_records.await_args_list:
        assert call.kwargs == {"replace_permissions": True}
        for record, permissions in call.args[0]:
            # Personal: no grants of its own, it inherits up to the App only the creator passes.
            assert permissions == [] and record.inherit_permissions
            out[record.external_record_id] = (record, permissions)
    return out


def _deleted(connector: HubSpotConnector) -> list[str]:
    return [c.args[1] for c in connector.data_entities_processor.delete_record_by_external_id.await_args_list]


async def test_a_super_admin_gets_every_record_and_file(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    connector.ensure_creator_user_app_relation.assert_awaited_once()
    connector.withdraw_app_users_except_creator.assert_awaited_once()
    connector.data_entities_processor.on_new_app_users.assert_not_called()
    connector.data_entities_processor.on_new_user_groups.assert_not_called()
    written = _written(connector)
    assert set(written) == {"0-3:11", "0-3:12", "0-5:21", "file:7"}
    deal = written["0-3:11"][0]
    assert isinstance(deal, DealRecord) and deal.record_type == RecordType.DEAL
    assert (deal.record_name, deal.amount, deal.owner_id) == ("Fleet rollout", 48000.0, "2")
    assert deal.weburl == "https://app-eu1.hubspot.com/contacts/248/record/0-3/11"
    assert deal.mime_type == MimeTypes.BLOCKS.value and deal.version == 0

    ticket = written["0-5:21"][0]
    assert isinstance(ticket, TicketRecord) and ticket.record_type == RecordType.TICKET
    assert (ticket.source_status, ticket.assignee_email) == ("New", "rep@acme.com")
    assert [r.external_record_id for r in ticket.related_external_records] == ["0-3:11"]

    file_record = written["file:7"][0]
    assert isinstance(file_record, FileRecord) and file_record.record_name == "spec.pdf"
    assert file_record.mime_type == MimeTypes.PDF.value
    assert file_record.external_revision_id == "md5:abc123"  # a rename alone does not re-index

    [groups_call] = connector.data_entities_processor.on_new_record_groups.await_args_list
    assert sorted(g.external_group_id for g, _ in groups_call.args[0]) == [
        "calls", "companies", "contacts", "deals", "emails", "files", "meetings", "notes", "products", "tasks", "tickets"]
    assert all(grants == [] and g.inherit_permissions for g, grants in groups_call.args[0])
    assert connector.records_sync_point.store["identity"] == {
        "user_id": "1", "owner_id": "102", "team_ids": [], "super_admin": True,
        "createdAtTimestamp": 1, "updatedAtTimestamp": 2}
    assert connector.full_sync_coverage().complete


def _shared_deals(hubspot: FakeHubSpot) -> None:
    hubspot.objects["deals"] += [
        _obj("13", dealname="Shared with rep", hubspot_owner_id="102", hs_shared_user_ids="3;2"),
        _obj("14", dealname="Shared with West", hubspot_owner_id="102", hs_shared_team_ids="t9;t1"),
        _obj("15", dealname="Admin's own", hubspot_owner_id="102"),
    ]
    hubspot.objects["products"] = [_obj("701", name="Tracker")]


async def test_a_user_gets_what_they_own_or_is_shared_with_them_or_their_team(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _shared_deals(hubspot)
    connector = _connector(hubspot, monkeypatch, creator="REP@acme.com")

    await connector.run_sync()

    # Owned (11), shared with the rep (13), shared with team West (14); not unassigned (12) or the admin's (15).
    # Products have no owner, so everyone gets them; files are for Super Admins only.
    assert set(_written(connector)) == {"0-3:11", "0-3:13", "0-3:14", "0-5:21", "0-7:701"}
    [search] = [c for c in hubspot.calls if c[0] == "search_objects" and c[1] == ("deals",)]
    assert [group["filters"][1] for group in search[2]["filter_groups"]] == [
        {"propertyName": "hs_shared_user_ids", "operator": "IN", "values": ["2"]},
        {"propertyName": "hubspot_owner_id", "operator": "IN", "values": ["101"]},
        {"propertyName": "hs_shared_team_ids", "operator": "IN", "values": ["t1"]},
    ]
    assert not [c for c in hubspot.calls if c[0] == "search_files"]
    assert _deleted(connector) == []


async def test_a_user_gets_no_link_to_or_name_of_a_record_that_is_not_theirs(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Deal 11 is the rep's; its company (501) and contact (601) have no owner and are shared with nobody.
    hubspot.details["contacts"]["601"]["hubspot_owner_id"] = "101"
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com")

    await connector.run_sync()

    deal = _written(connector)["0-3:11"][0]
    assert [r.external_record_id for r in deal.related_external_records] == ["0-1:601"]
    text = json.loads(b"".join([c async for c in (await connector.stream_record(deal)).body_iterator]))["block_groups"][0]["data"]
    assert "Maya Chen" in text and "Northwind" not in text


async def test_a_record_that_stops_being_theirs_is_dropped(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"0-3:11"})
    await connector.run_sync()
    since = connector.records_sync_point.store["deals"]["lastModifiedMs"]
    connector.data_entities_processor.on_new_records.reset_mock()
    later = datetime.fromtimestamp(since / 1000 + 60, tz=timezone.utc)
    hubspot.objects["deals"] = [_obj("11", updated=later, dealname="Fleet rollout", hubspot_owner_id="102"),
                                _obj("16", updated=later, dealname="Not stored, not theirs", hubspot_owner_id="102")]

    await connector.run_sync()

    assert "0-3:11" not in _written(connector)
    assert _deleted(connector) == ["0-3:11"]  # 16 was never stored, so there is nothing to delete


async def test_a_team_change_rereads_everything_and_drops_what_is_no_longer_theirs(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Leaving a team changes no record, so the sync notices it from who it last read for.
    _shared_deals(hubspot)
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"0-3:11", "0-3:13", "0-3:14"})
    await connector.run_sync()
    hubspot.teams = []
    connector.data_entities_processor.on_new_records.reset_mock()
    hubspot.calls.clear()

    await connector.run_sync()

    assert [c for c in hubspot.calls if c[0] == "list_objects" and c[1] == ("deals",) and not c[2].get("archived")]
    assert {k for k in _written(connector) if k.startswith("0-3:")} == {"0-3:11", "0-3:13"}
    assert _deleted(connector) == ["0-3:14"]
    assert connector.records_sync_point.store["identity"]["team_ids"] == []


async def test_an_unchanged_user_reads_only_what_changed(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com")
    await connector.run_sync()
    hubspot.calls.clear()

    await connector.run_sync()

    assert not [c for c in hubspot.calls if c[0] == "list_objects" and not c[2].get("archived") and c[1] != ("products",)]
    assert [c for c in hubspot.calls if c[0] == "search_objects" and c[1] == ("deals",)]


async def test_a_super_admin_demoted_loses_the_files(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, stored={"file:7", "0-3:12"})
    await connector.run_sync()
    hubspot.users[0]["super_admin"] = False

    await connector.run_sync()

    assert sorted(_deleted(connector)) == ["0-3:12", "file:7"]


async def test_streaming_refuses_what_is_no_longer_theirs(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com")
    await connector.run_sync()
    deal = _written(connector)["0-3:11"][0]
    hubspot.objects["deals"][0]["properties"]["hubspot_owner_id"] = "102"
    file_record = MagicMock(record_type=RecordType.FILE, external_record_id="file:7")

    for record in (deal, file_record):
        with pytest.raises(HTTPException) as raised:
            await connector.stream_record(record)
        assert raised.value.status_code == 403


async def test_no_hubspot_user_with_the_creators_email_stops_the_sync(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _connector(hubspot, monkeypatch, creator="stranger@acme.com")

    with pytest.raises(ConnectorInitError, match="No active HubSpot user has the email of the PipesHub account"):
        await connector.run_sync()
    with pytest.raises(ConnectorInitError, match="No active HubSpot user has the email of the PipesHub account"):
        await connector.test_connection_and_access()

    connector.notify.assert_awaited_once()
    connector.data_entities_processor.on_new_records.assert_not_awaited()
    connector.ensure_creator_user_app_relation.assert_not_awaited()
    # Removed from HubSpot after an earlier sync: what that sync stored stops being readable.
    connector.data_entities_processor.withdraw_app_user_access.assert_awaited()
    assert "stranger@acme.com" not in connector.notify.await_args.args[3]


async def test_activities_people_and_products_become_records(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.objects["notes"] = [_obj("31", hs_note_body="<p>Asked for a <b>pilot</b> in Q3.</p><p>More later</p>",
                                     hubspot_owner_id="101")]
    hubspot.objects["calls"] = [_obj("32", hs_call_title="Discovery call", hs_call_body="Budget is approved",
                                     hs_call_duration="125000", hs_call_recording_url="https://rec.example/1",
                                     hs_timestamp="2026-11-01T10:00:00Z", hubspot_owner_id="101")]
    hubspot.objects["emails"] = [_obj("33", hs_email_subject="Re: pricing", hs_email_text="See the attached quote",
                                      hs_email_from_email="rep@acme.com", hs_email_to_email="maya@northwind.example;ops@northwind.example",
                                      hubspot_owner_id="101")]
    hubspot.objects["contacts"] = [_obj("601", firstname="Maya", lastname="Chen", email="maya@northwind.example",
                                        jobtitle="CTO", hubspot_owner_id="101")]
    hubspot.objects["companies"] = [_obj("501", name="Northwind", domain="northwind.example", industry="Logistics"),
                                    _obj("502", domain="bluepeak.example")]
    hubspot.objects["products"] = [_obj("701", name="Tracker", price="99", hs_sku="TRK-1")]
    hubspot.links[("notes", "deals")] = {"31": ["11"]}
    hubspot.links[("deals", "line_items")] = {"11": ["801"]}
    hubspot.details["line_items"] = {"801": {"name": "Tracker", "quantity": "40", "price": "99", "amount": "3960"}}
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    written = _written(connector)
    note = written["0-46:31"][0]
    assert isinstance(note, CommentRecord) and note.record_type == RecordType.COMMENT
    assert note.record_name == "Asked for a **pilot** in Q3." and note.author_source_id == "2"
    assert [r.external_record_id for r in note.related_external_records] == ["0-3:11"]
    call, _ = written["0-48:32"]
    assert isinstance(call, MeetingRecord) and (call.record_name, call.duration_minutes) == ("Discovery call", 2)
    assert call.recording_url == "https://rec.example/1"
    email, _ = written["0-49:33"]
    assert isinstance(email, MailRecord) and email.record_type == RecordType.MAIL
    assert email.to_emails == ["maya@northwind.example", "ops@northwind.example"]
    contact = written["0-1:601"][0]
    assert isinstance(contact, WebpageRecord) and contact.record_name == "Maya Chen"
    assert isinstance(written["0-2:501"][0], WebpageRecord)
    assert written["0-2:502"][0].record_name == "bluepeak.example"
    product = written["0-7:701"][0]
    assert isinstance(product, ProductRecord) and (product.sku, product.list_price) == ("TRK-1", 99.0)

    body = json.loads(b"".join([c async for c in (await connector.stream_record(written["0-3:11"][0])).body_iterator]))
    assert "## Line items" in body["block_groups"][0]["data"]
    assert "- Tracker (qty 40, unit price 99, total 3960)" in body["block_groups"][0]["data"]


async def test_lists_every_page(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.objects["deals"] = [_obj(str(i), dealname=f"Deal {i}") for i in range(250)]
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert len([k for k in _written(connector) if k.startswith("0-3:")]) == 250


async def test_streamed_text_names_the_linked_contacts_and_companies(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    deal = _written(connector)["0-3:11"][0]

    response = await connector.stream_record(deal)

    body = json.loads(b"".join([chunk async for chunk in response.body_iterator]))
    text = body["block_groups"][0]["data"]
    assert "# Fleet rollout" in text and "**Stage:** Qualified" in text and "**Owner:** Rita Rep <rep@acme.com>" in text
    assert "Wants **ETA** tracking" in text
    assert "- Northwind (northwind.example)" in text and "- Maya Chen (maya@northwind.example)" in text
    # The revision is the hash of exactly this text, so a stream after an unchanged sync matches it.
    from app.connectors.sources.hubspot.mapping import content_revision
    assert deal.external_revision_id == content_revision(text)


def test_revision_ignores_a_rename_but_not_a_content_edit() -> None:
    from app.connectors.sources.hubspot.mapping import content_revision
    base = content_revision("# Fleet rollout\n\n**Amount:** 100\n")
    assert content_revision("# Fleet rollout v2\n\n**Amount:** 100\n") == base
    assert content_revision("# Fleet rollout\n\n**Amount:** 200\n") != base


async def test_stream_of_a_deleted_object_is_404(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    deal = _written(connector)["0-3:11"][0]
    hubspot.objects["deals"] = []

    with pytest.raises(HTTPException) as raised:
        await connector.stream_record(deal)
    assert raised.value.status_code == 404


async def test_incremental_sync_reads_changes_and_deletes_archived(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    since = connector.records_sync_point.store["deals"]["lastModifiedMs"]
    connector.data_entities_processor.on_new_records.reset_mock()
    hubspot.calls.clear()
    later = datetime.fromtimestamp(since / 1000 + 60, tz=timezone.utc)
    hubspot.objects["deals"] = [_obj("11", updated=later, dealname="Fleet rollout v2", hubspot_owner_id="102")]
    hubspot.archived["deals"] = [{"id": "12", "archived": True, "archived_at": later},
                                 {"id": "13", "archived": True, "archived_at": T0}]

    await connector.run_sync()

    searches = [c for c in hubspot.calls if c[0] == "search_objects" and c[1] == ("deals",)]
    assert searches and searches[0][2]["filter_groups"][0]["filters"][0]["value"] == str(since)
    assert not [c for c in hubspot.calls if c[0] == "list_objects" and c[1] == ("deals",) and not c[2].get("archived")]
    assert _written(connector)["0-3:11"][0].record_name == "Fleet rollout v2"
    assert _deleted(connector) == ["0-3:12"]  # archived before the last run: already handled then


async def test_incremental_sync_finds_contacts_by_their_own_modified_property(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    since = connector.records_sync_point.store["contacts"]["lastModifiedMs"]
    later = datetime.fromtimestamp(since / 1000 + 60, tz=timezone.utc)
    contact = _obj("602", updated=later, firstname="Elena", lastname="Park")
    contact["properties"]["lastmodifieddate"] = contact["properties"].pop("hs_lastmodifieddate")
    hubspot.objects["contacts"] = [contact]

    await connector.run_sync()

    assert _written(connector)["0-1:602"][0].record_name == "Elena Park"
    assert connector.records_sync_point.store["contacts"]["lastModifiedMs"] >= later.timestamp() * 1000 - 60_000


async def test_a_failed_page_holds_the_checkpoint_and_marks_coverage_incomplete(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hubspot.failures["batch_read_associations"] = [HubSpotResponse(
        success=False, status_code=500, error="ERROR: boom (HTTP 500)")]
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert "0-3:11" not in _written(connector)
    assert connector.records_sync_point.store["deals"]["lastModifiedMs"] < T0.timestamp() * 1000
    assert not connector.full_sync_coverage().complete


async def test_throttling_is_retried(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.failures["list_teams"] = [HubSpotResponse(
        success=False, status_code=429, policy_name="TEN_SECONDLY_ROLLING", retry_after=0.0,
        error="RATE_LIMIT: slow down (HTTP 429)")]
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert len([c for c in hubspot.calls if c[0] == "list_teams"]) == 2


async def test_daily_limit_stops_the_sync_and_notifies(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.failures["list_teams"] = [HubSpotResponse(
        success=False, status_code=429, policy_name="DAILY", error="RATE_LIMIT: daily limit (HTTP 429)")]
    connector = _connector(hubspot, monkeypatch)

    with pytest.raises(connector_module.HubSpotQuotaError):
        await connector.run_sync()
    connector.notify.assert_awaited_once()
    connector.data_entities_processor.on_new_records.assert_not_awaited()


async def test_a_rejected_static_token_stops_without_retrying(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.failures["get_account_details"] = [HubSpotResponse(
        success=False, status_code=401, category="INVALID_AUTHENTICATION",
        error="INVALID_AUTHENTICATION: Authentication credentials not found. (HTTP 401)")]
    connector = _connector(hubspot, monkeypatch)

    with pytest.raises(HubSpotAuthError):
        await connector.run_sync()

    assert len([c for c in hubspot.calls if c[0] == "get_account_details"]) == 1
    message = connector.notify.await_args.args[3]
    assert "Authentication credentials not found" in message and "secret" not in message
    logged = " ".join(str(a) for call in connector.logger.mock_calls for a in call.args)
    assert "pat-secret" not in logged and "refresh-secret" not in logged


async def test_an_oauth_401_refreshes_once_and_retries(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.failures["get_account_details"] = [HubSpotResponse(success=False, status_code=401, error="expired (HTTP 401)")]
    connector = _connector(hubspot, monkeypatch, auth_type="OAUTH")
    connector.config_service.get_config = AsyncMock(return_value={"credentials": {"access_token": "pat-secret"}})
    refresh = MagicMock(refresh_now=AsyncMock())
    monkeypatch.setattr(connector_module.startup_service, "get_token_refresh_service", lambda: refresh)

    await connector.run_sync()

    refresh.refresh_now.assert_awaited_once_with(CONNECTOR_ID, "HUBSPOT", "refresh-secret")
    assert len([c for c in hubspot.calls if c[0] == "get_account_details"]) == 2


async def test_connection_test_names_every_missing_scope(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    # HubSpot's 403 does not always say which scope is missing; the probe that failed does.
    refused = HubSpotResponse(success=False, status_code=403, category="MISSING_SCOPES",
                              error="MISSING_SCOPES: The scope needed for this API call isn't available (HTTP 403)")
    hubspot.failures["list_users"] = [refused]
    hubspot.failures["search_files"] = [refused]
    connector = _connector(hubspot, monkeypatch)

    with pytest.raises(ConnectorInitError, match="missing the HubSpot scopes settings.users.read, files.read"):
        await connector.test_connection_and_access()


async def test_connection_test_says_a_rejected_key_is_wrong(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot.failures["get_account_details"] = [HubSpotResponse(
        success=False, status_code=401, error="INVALID_AUTHENTICATION: Authentication credentials not found (HTTP 401)")]
    connector = _connector(hubspot, monkeypatch)

    with pytest.raises(ConnectorInitError, match="did not accept the sign-in.*copied in full"):
        await connector.test_connection_and_access()


async def test_connection_test_passes_with_every_scope(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _connector(hubspot, monkeypatch).test_connection_and_access()


async def test_indexing_filter_off_stores_without_indexing(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)
    indexing = MagicMock(is_enabled=MagicMock(side_effect=lambda key, default=True: key != "deals"))
    sync = MagicMock(is_enabled=MagicMock(return_value=False))
    monkeypatch.setattr(connector_module, "load_connector_filters", AsyncMock(return_value=(sync, indexing)))

    await connector.run_sync()

    written = _written(connector)
    assert written["0-3:11"][0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
    assert written["0-5:21"][0].indexing_status != ProgressStatus.AUTO_INDEX_OFF.value


async def test_deleted_meetings_are_not_listed(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    # Live HubSpot answers 400 to paging archived meetings (object type 0-47).
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    hubspot.calls.clear()

    await connector.run_sync()

    archived_listings = {c[1][0] for c in hubspot.calls if c[0] == "list_objects" and c[2].get("archived")}
    assert archived_listings == {"deals", "tickets", "tasks", "notes", "calls", "emails", "contacts", "companies", "products"}


async def test_a_type_without_its_scope_is_skipped_and_the_rest_syncs(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = HubSpotResponse(success=False, status_code=403, category="MISSING_SCOPES",
                              error="MISSING_SCOPES: This app hasn't been granted all required scopes (HTTP 403)")
    real_list = hubspot._list_objects

    def list_objects(object_type: str, **kwargs: object) -> HubSpotResponse:
        return missing if object_type == "emails" else real_list(object_type, **kwargs)
    hubspot._list_objects = list_objects
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert {"0-3:11", "0-5:21", "file:7"} <= set(_written(connector))
    # Nothing is deleted on the strength of a listing that did not run.
    assert not connector.full_sync_coverage().complete
    [notice] = connector.notify.await_args_list
    assert "Emails" in notice.args[3] and "sales-email-read" in notice.args[3]


async def test_a_hubspot_user_without_an_active_owner_is_refused(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    # teammate@acme.com (user 3) has no active owner: HubSpot deactivated them.
    connector = _connector(hubspot, monkeypatch, creator="teammate@acme.com")

    with pytest.raises(ConnectorInitError, match="deactivated or has no HubSpot owner record"):
        await connector.run_sync()
    connector.data_entities_processor.on_new_records.assert_not_awaited()
    # Records an earlier sync stored stop being readable: the creator's access is withdrawn too.
    [withdrawn] = connector.data_entities_processor.withdraw_app_user_access.await_args_list
    assert [u.email for u in withdrawn.args[1]] == ["teammate@acme.com"]


async def test_a_refused_pipeline_read_skips_only_that_type(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = HubSpotResponse(success=False, status_code=403, category="MISSING_SCOPES", error="MISSING_SCOPES (HTTP 403)")
    real_pipelines = hubspot._list_pipelines
    hubspot._list_pipelines = lambda object_type: missing if object_type == "tickets" else real_pipelines(object_type)
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert "0-3:11" in _written(connector)


async def test_a_repeated_page_cursor_stops_the_listing(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    hubspot._list_users = lambda limit=100, after=None: HubSpotResponse(
        success=True, data={"results": [], "paging": {"next": {"after": "5"}}})
    connector = _connector(hubspot, monkeypatch)

    with pytest.raises(RuntimeError, match="repeated the page cursor"):
        await connector.run_sync()


async def test_a_failed_archive_sweep_keeps_the_checkpoint(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch)
    await connector.run_sync()
    before = connector.records_sync_point.store["deals"]["lastModifiedMs"]
    real_list = hubspot._list_objects

    def list_objects(object_type: str, **kwargs: object) -> HubSpotResponse:
        if kwargs.get("archived"):
            return HubSpotResponse(success=False, status_code=500, error="ERROR: boom (HTTP 500)")
        return real_list(object_type, **kwargs)
    hubspot._list_objects = list_objects

    with pytest.raises(connector_module.HubSpotApiError):
        await connector.run_sync()
    assert connector.records_sync_point.store["deals"]["lastModifiedMs"] == before


async def test_one_failed_file_deletion_does_not_keep_the_other_files(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"file:7", "file:8", "file:9"})
    delete = connector.data_entities_processor.delete_record_by_external_id
    delete.side_effect = lambda connector_id, external_id: (_ for _ in ()).throw(RuntimeError("cascade failed")) \
        if external_id == "file:8" else None

    with pytest.raises(RuntimeError, match="1 of 3 HubSpot records could not be deleted"):
        await connector.run_sync()

    assert sorted(c.args[1] for c in delete.await_args_list if c.args[1].startswith("file:")) == ["file:7", "file:8", "file:9"]
    assert "identity" not in connector.records_sync_point.store


async def test_a_reread_cut_short_is_done_again_on_the_next_sync(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    _shared_deals(hubspot)
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com")
    await connector.run_sync()
    hubspot.teams = []  # the rep leaves team West: a re-read is due
    hubspot.failures["batch_read_associations"] = [HubSpotResponse(success=False, status_code=500, error="boom (HTTP 500)")]
    await connector.run_sync()  # one page fails: the re-read is incomplete
    assert connector.records_sync_point.store["identity"].get("reread_pending") is True
    hubspot.calls.clear()

    await connector.run_sync()

    # The fingerprint now matches, but the unfinished re-read is still done in full.
    assert [c for c in hubspot.calls if c[0] == "list_objects" and c[1] == ("deals",) and not c[2].get("archived")]
    assert connector.records_sync_point.store["identity"]["team_ids"] == []


async def test_files_are_revoked_before_crm_work_can_stop_the_sync(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"file:7"})
    real_search = hubspot._search_objects

    def search_objects(object_type: str, **kwargs: object) -> HubSpotResponse:
        if object_type == "deals":
            return HubSpotResponse(success=False, status_code=429, policy_name="DAILY", error="RATE_LIMIT: daily (HTTP 429)")
        return real_search(object_type, **kwargs)
    hubspot._search_objects = search_objects

    with pytest.raises(connector_module.HubSpotQuotaError):
        await connector.run_sync()
    assert "file:7" in _deleted(connector)


async def test_a_linked_read_refused_for_a_scope_skips_the_type_and_says_so(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hubspot.failures["batch_read_associations"] = [HubSpotResponse(
        success=False, status_code=403, category="MISSING_SCOPES", error="MISSING_SCOPES (HTTP 403)")]
    connector = _connector(hubspot, monkeypatch)

    await connector.run_sync()

    assert "0-3:11" not in _written(connector) and "0-5:21" in _written(connector)
    assert "deals" not in connector.records_sync_point.store  # the checkpoint did not move
    [notice] = connector.notify.await_args_list
    assert "Deals" in notice.args[3]


async def test_a_reread_still_sweeps_archived_records_from_the_saved_checkpoint(
    hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _shared_deals(hubspot)
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com")
    await connector.run_sync()
    since = connector.records_sync_point.store["deals"]["lastModifiedMs"]
    later = datetime.fromtimestamp(since / 1000 + 60, tz=timezone.utc)
    hubspot.archived["deals"] = [{"id": "11", "archived": True, "archived_at": later}]
    hubspot.teams = []  # a re-read, which lists only active deals

    await connector.run_sync()

    assert "0-3:11" in _deleted(connector)


async def test_one_failed_revocation_does_not_keep_the_other_records(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"0-3:11", "0-5:21"})
    await connector.run_sync()
    since = connector.records_sync_point.store["deals"]["lastModifiedMs"]
    later = datetime.fromtimestamp(since / 1000 + 60, tz=timezone.utc)
    hubspot.objects["deals"] = [_obj("11", updated=later, hubspot_owner_id="102"),
                                _obj("15", updated=later, hubspot_owner_id="102")]
    delete = connector.data_entities_processor.delete_record_by_external_id
    delete.side_effect = lambda connector_id, external_id: (_ for _ in ()).throw(RuntimeError("cascade failed")) \
        if external_id == "0-3:11" else None
    hubspot.objects["tickets"][0] = _obj("21", updated=later, subject="Login broken", hubspot_owner_id="102")

    await connector.run_sync()

    # The deal's deletion failed, the ticket's was still tried, and the deals checkpoint stayed behind.
    assert {"0-3:11", "0-5:21"} <= {c.args[1] for c in delete.await_args_list}
    assert connector.records_sync_point.store["deals"]["lastModifiedMs"] < later.timestamp() * 1000
    assert not connector.full_sync_coverage().complete


async def test_reindex_checks_each_record_at_hubspot(hubspot: FakeHubSpot, monkeypatch: pytest.MonkeyPatch) -> None:
    _shared_deals(hubspot)
    connector = _connector(hubspot, monkeypatch, creator="rep@acme.com", stored={"0-3:14"})
    await connector.run_sync()
    written = _written(connector)
    deal, ticket, shared = written["0-3:11"][0], written["0-5:21"][0], written["0-3:14"][0]
    hubspot.objects["deals"][0]["properties"]["dealname"] = "Fleet rollout v2"  # renamed at HubSpot
    hubspot.objects["deals"][3]["properties"]["hs_shared_team_ids"] = ""  # 14 no longer shared with West
    processor = connector.data_entities_processor
    processor.on_new_records.reset_mock()

    await connector.reindex_records([deal, ticket, shared])

    [upsert] = processor.on_new_records.await_args_list
    assert [r.record_name for r, _ in upsert.args[0]] == ["Fleet rollout v2"]
    [republish] = processor.reindex_existing_records.await_args_list
    assert [r.external_record_id for r in republish.args[0]] == ["0-5:21"]
    assert "0-3:14" in _deleted(connector)
