"""Zendesk ticket custom field values end to end: the Zendesk connector syncs from the connectors simulator into a real
graph store, and a question on a ticket field's key is answered through ``find_records`` with the catalog and coverage
the connector stored. The simulator's own ticket listing is the truth.

Only the configuration store (in memory), the broker (a recorder) and notifications are stand-ins.

- A new install: one full sync writes every ticket's values, the portal field's key reads ``indexed``, and a question
  gives an exact total equal to the simulator's count. A field Zendesk shows to staff alone, and a deactivated one,
  are kept but not served.
- An existing install: a full sync made while Zendesk wrote no values, then Zendesk on the writers list and an ordinary
  (not full) run. The ticket model moves, so that run reads every ticket again, writes every value, and the key reaches
  ``indexed`` with the same exact total. Re-reading those unchanged tickets sends no record event, so nothing is
  indexed again.

Needs a simulator serving Zendesk with custom fields (CONNSIM_URL) and a store:

  rtest-remote.sh --stores neo4j,postgres --sim <ref> --sim-serve zendesk \\
    oss <branch> <label> -- tests/integration/graph_db/test_zendesk_ticket_values_simulator.py -m integration
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.core import org_context
from app.core.org_context import OrgContext, bind
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import Visibility
from app.services.graph_db import attr_rev
from tests.integration.connector_sim.harness import (
    SIM,
    Org,
    Producer,
    Router,
    bounded,
    sim_url,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1200)]

logger = logging.getLogger("zendesk-values-sim")
SUFFIXES = (".zendesk.com", ".zdusercontent.com", ".zendeskusercontent.com")
OAUTH = {"client_id": "pipeshub-client", "client_secret": "pipeshub-secret", "access_token": "zd-sim-access-1",
         "refresh_token": "zd-sim-refresh-1", "user": "admin", "scope": "read",
         "redirect_uri": "http://localhost:3001/connectors/oauth/callback/Zendesk"}
RUN_S = 900
RECORD_EVENTS = ("newRecord", "updateRecord", "reindexRecord")
REGION, PRODUCTS, UNITS, LEGACY = 1900000001, 1900000002, 1900000005, 1900000013


def _options(*tags: str) -> list[dict[str, str]]:
    return [{"name": t.split("_", 1)[1].title(), "value": t} for t in tags]


TICKET_FIELDS: list[dict[str, Any]] = [
    {"id": REGION, "key": "region", "type": "tagger", "title": "Region", "visible_in_portal": True,
     "options": _options("region_north", "region_south", "region_east", "region_west")},
    {"id": PRODUCTS, "key": "products", "type": "multiselect", "title": "Affected Products", "visible_in_portal": True,
     "options": _options("product_ledger", "product_vault", "product_relay")},
    {"id": 1900000003, "key": "escalated", "type": "checkbox", "title": "Escalated", "visible_in_portal": False,
     "tag": "escalated"},
    {"id": UNITS, "key": "units", "type": "integer", "title": "Units Affected", "visible_in_portal": False},
    {"id": 1900000009, "key": "notes", "type": "textarea", "title": "Internal Notes", "visible_in_portal": False},
    {"id": LEGACY, "key": "legacy_tier", "type": "tagger", "title": "Legacy Tier", "visible_in_portal": True,
     "active": False, "options": _options("tier_gold", "tier_silver")},
]
#: (region, products, units, legacy tier) per ticket; None is unset.
SEEDED: list[tuple[str | None, list[str] | None, int | None, str | None]] = [
    ("region_north", ["product_ledger", "product_vault"], 42, None),
    ("region_north", None, 3, "tier_gold"),
    ("region_south", ["product_relay"], None, None),
    (None, None, None, "tier_silver"),
    ("region_west", ["product_vault"], 7, None),
]


class Recorder(Producer):
    """The broker, keeping each record event the processor sends."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def _keep(self, message: Any) -> None:  # noqa: ANN401
        text = str(message)
        self.events += [e for e in RECORD_EVENTS if f"'{e}'" in text or f'"{e}"' in text]

    async def send_message(self, topic: str, payload: Any, key: str | None = None) -> bool:  # noqa: ANN401
        self._keep(payload)
        return True

    async def send_messages(self, topic: str, messages: list, **_: Any) -> list[bool]:  # noqa: ANN401
        for m in messages:
            self._keep(m)
        return [True] * len(messages)


@pytest.fixture(params=["neo4j", "postgres"])
async def org(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    if not sim_url("zendesk"):
        pytest.skip("set CONNSIM_URL to a simulator serving zendesk (rtest-remote.sh --sim <ref> --sim-serve zendesk)")
    assert entities.writes_claims(Connectors.ZENDESK), "Zendesk is on the writers list"
    assert attr_rev.ATTR_REV_WRITE
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            provider, _db, org_id = await stack.enter_async_context(connect_postgres(logger))
            provider = provider._p
        else:
            try:
                provider = await connect_neo4j(logger, monkeypatch)
            except pytest.skip.Exception:
                raise
            except Exception as exc:
                backend_unavailable("neo4j", exc)
            org_id = f"org-zdvs-{uuid.uuid4().hex[:10]}"

            async def wipe() -> None:
                await provider.client.execute_query(
                    "MATCH (n) WHERE n.orgId = $org OR (n:Organization AND n.id = $org) DETACH DELETE n",
                    parameters={"org": org_id})
            stack.push_async_callback(wipe)
        with org_context.for_org(org_id, job="zendesk-values-sim"):
            yield Org(provider, org_id, logger)


class World:
    """An account of the test's own in the simulator, as the connector's admin reads it."""

    def __init__(self, org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
        self.org, self.monkeypatch = org, monkeypatch
        self.subdomain = f"zdvals{uuid.uuid4().hex[:6]}"
        self.api = {"Host": f"{self.subdomain}.zendesk.com", "Authorization": f"Bearer {OAUTH['access_token']}"}
        self.http = httpx.AsyncClient(base_url=SIM, timeout=120)
        self.truth: dict[str, dict[int, Any]] = {}  # ticket id -> field id -> value as Zendesk serves it

    async def call(self, method: str, path: str, body: Any = None, *, api: bool = False) -> Any:  # noqa: ANN401
        r = await self.http.request(method, path, json=body, headers=self.api if api else None)
        assert r.status_code < 400, f"simulator {method} {path}: {r.status_code} {r.text[:300]}"
        return r.json() if r.content and r.status_code != 204 else None

    async def seed(self) -> None:
        Router(self.monkeypatch, lambda h: (h or "").lower().endswith(SUFFIXES)).install()
        await self.call("DELETE", "/_sim/faults")
        await self.call("DELETE", "/_sim/zendesk/behaviours")
        tickets = []
        for n, (region, products, units, legacy) in enumerate(SEEDED):
            values = {k: v for k, v in (("region", region), ("products", products), ("units", units),
                                        ("legacy_tier", legacy)) if v is not None}
            tickets.append({"key": f"t{n}", "subject": f"Values ticket {n}", "requester": "alice", "group": "support",
                            "custom_fields": values})
        await self.call("PUT", "/_sim/zendesk/scenario", {
            "subdomain": self.subdomain, "seed": 5, "clock": "real", "oauth": dict(OAUTH),
            "ticket_fields": TICKET_FIELDS,
            "groups": [{"key": "support", "name": "Support", "default": True}],
            "organizations": [{"key": "org", "name": "Org", "shared_tickets": True}],
            "users": [{"key": "admin", "name": "Admin", "email": "admin@corp.example", "role": "admin",
                       "groups": ["support"]},
                      {"key": "alice", "name": "Alice", "email": "alice@customer.example", "organization": "org"}],
            "tickets": tickets})
        served = (await self.call("GET", "/api/v2/tickets.json?per_page=100", api=True))["tickets"]
        assert len(served) == len(SEEDED), [t["subject"] for t in served]
        self.truth = {str(t["id"]): {int(f["id"]): f["value"] for f in t.get("custom_fields") or ()} for t in served}
        await self.org.setup([("admin@corp.example", "Admin"), ("alice@customer.example", "Alice")])

    async def connector(self) -> Any:  # noqa: ANN401
        from app.connectors.sources.zendesk.connector import ZendeskConnector

        return await self.org.add_connector(
            ZendeskConnector, Connectors.ZENDESK.value, "Zendesk",
            auth={"authType": "OAUTH", "subdomain": self.subdomain, "clientId": OAUTH["client_id"],
                  "clientSecret": OAUTH["client_secret"], "redirectUri": OAUTH["redirect_uri"]},
            credentials={"access_token": OAUTH["access_token"], "refresh_token": OAUTH["refresh_token"]},
            created_by=f"user-{self.org.user_key['admin@corp.example']}")

    async def run(self, connector: Any, what: str, *, full: bool) -> None:  # noqa: ANN401
        if not full:
            await bounded(f"{what} sync", connector.run_sync(), RUN_S)
            return
        app_id = connector.connector_id
        await self.org.p.delete_sync_points_by_connector_id(connector_id=app_id)
        processor, seen = _begin_full_sync_run(connector, app_id)
        try:
            await bounded(f"{what} sync", connector.run_sync(), RUN_S)
            await _unlink_what_full_sync_missed(connector, app_id, self.org.p, self.org.logger, seen)
        finally:
            with contextlib.suppress(Exception):
                processor.end_full_sync_run(app_id, seen)

    async def definitions(self, connector_id: str) -> dict[int, Any]:
        stored = await GenerationalCatalogStore(self.org.config).load(self.org.org)
        return {int(d.key.rsplit("/", 1)[1]): d for d in stored
                if d.connector_id == connector_id and d.key.rsplit("/", 1)[1].isdigit()}

    async def stored_maps(self, connector_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for doc in await self.org.records(connector_id):
            if doc.get("recordType") != "TICKET":
                continue
            record = await self.org.p.get_document(doc["id"], CollectionNames.RECORDS.value)
            out[str(doc["externalRecordId"])] = decode_map(record, SOURCE_ATTRIBUTES) or {}
        return out

    async def ask(self, **args: Any) -> tuple[bool, str]:  # noqa: ANN401
        """``find_records`` as the admin's PipesHub user, with the stored catalog and coverage."""
        email = "admin@corp.example"
        user_id = f"user-{self.org.user_key[email]}"
        context = await self.org.context(email)
        mp = self.monkeypatch
        mp.setattr(op, "load_entity_access_context", AsyncMock(return_value=context))
        mp.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        mp.setattr(op, "remember_record_ids", MagicMock())
        mp.setattr(op, "note_retrieved_by", MagicMock())
        mp.setattr(op, "_caller_note", AsyncMock(return_value=""))
        state = _state()
        state.update(graph_provider=self.org.p, user_id=user_id, config_service=self.org.config,
                     current_time="2027-01-02T10:00:00+00:00", timezone="UTC")
        with bind(OrgContext(self.org.org, user_id, "user", "jwt", "it")):
            return await op.execute_find_records(state, **args)

    async def check(self, connector_id: str, what: str) -> None:
        defs = await self.definitions(connector_id)
        assert set(defs) == {REGION, PRODUCTS, 1900000003, UNITS, LEGACY}, (what, sorted(defs))
        assert defs[REGION].visibility is not Visibility.RESTRICTED
        assert all(defs[f].visibility is Visibility.RESTRICTED for f in (1900000003, UNITS, LEGACY)), what
        coverage = await CoverageStore(self.org.config).load(self.org.org, connector_id)
        assert coverage.get(defs[REGION].key) == INDEXED, (what, coverage)
        maps = await self.stored_maps(connector_id)
        assert set(maps) == set(self.truth), what
        for ticket, served in self.truth.items():
            stored = maps[ticket]
            assert stored.get(defs[REGION].key) == served.get(REGION), (what, ticket)
            assert set(stored.get(defs[PRODUCTS].key) or []) == set(served.get(PRODUCTS) or []), (what, ticket)
            assert (stored.get(defs[LEGACY].key) is None) == (served.get(LEGACY) is None), (what, ticket)
            assert "Replace" not in str(stored), "a long text field is never a value"
        want = sum(1 for v in self.truth.values() if v.get(REGION) == "region_north")
        ok, text = await self.ask(where=[{"field": defs[REGION].key, "in": ["region_north"]}], limit=0)
        assert ok and text.splitlines()[0] == f"Total: {want} matching records you can open (exact)", (what, text)
        # Kept but restricted: refused as a key the asker cannot see, never answered from the stored values.
        ok, text = await self.ask(where=[{"field": defs[UNITS].key, "from": 5}], limit=0)
        assert not ok and "matching records" not in text, (what, text)


async def test_zendesk_new_install_gives_an_exact_total(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(org, monkeypatch)
    await w.seed()
    connector = await w.connector()
    await w.run(connector, "new_install.full", full=True)
    await w.check(connector.connector_id, "new install")


async def test_zendesk_existing_install_reaches_indexed_without_a_full_sync(
        org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(org, monkeypatch)
    await w.seed()
    connector = await w.connector()
    with monkeypatch.context() as off:
        off.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
        await w.run(connector, "existing_install.full_without_values", full=True)
    maps = await w.stored_maps(connector.connector_id)
    assert maps and all(not m for m in maps.values())
    assert INDEXED not in (await CoverageStore(org.config).load(org.org, connector.connector_id)).values()

    recorder = Recorder()
    org.processor.messaging_producer = recorder
    await w.run(connector, "existing_install.model_reread", full=False)
    assert recorder.events == [], "re-reading unchanged tickets sends no record event"
    await w.check(connector.connector_id, "existing install")
