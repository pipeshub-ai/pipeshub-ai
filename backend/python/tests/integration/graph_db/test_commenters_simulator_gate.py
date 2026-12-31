"""The commenter gate: the real Jira Cloud and Confluence Cloud connectors against the connectors simulator, on a real
graph store, with the simulator's own account of who commented as the truth.

Only the configuration store (in memory), the broker (a recorder) and notifications are stand-ins; the connectors, the
entities processor, the graph provider and the record query run as they ship. Indexing is played by calling the
connector's ``stream_record`` inside ``streaming_for_indexing``, as the indexing service does.

The truth is ``GET /_sim/jira/commenters`` (per issue: authors of an unrestricted comment, and those whose every comment
is restricted to a group or a role or is a Service Management internal note) and ``GET /_sim/confluence/commenters``
(per page: every comment's author, footer and inline, replies included, with the account type). An app account is
nobody: no edge, no count.

What it checks, per store:

- Records stored before the connector wrote commenters say "at least" until the commenter backfill stamps the connector
  at ``COMMENTERS_BACKFILL_VERSION``, and are exact after it; the backfill and a later full sync write the same edges.
- Every Jira issue and every streamed Confluence page: ``COMMENTED_BY`` edges and ``commenterCount`` equal the truth,
  and ``commentersPartial`` is true exactly where a commenter has no edge (the 51-commenter issue).
- A person whose only comments are restricted (or an internal note) has no edge, no count, is not named in the issue's
  text, and a question about them is exact without those issues. An app account gets no edge and no count.
- The cap: 51 commenters on one issue of project A (each project synced by its own Jira connector, so a question is
  scoped to a project by its source). Scoped to project B, a named commenter question is exact and equals
  the truth; scoped to A it says "at least" and its total is at most the truth; an asker who cannot open that issue
  gets an exact answer. The assignee role never carries the line.
- Confluence: a page not streamed yet keeps the line while its connector is in scope and only then; a page the sync
  account loses sight of is dropped and its commenters are not counted; a connector with "Index page comments" off
  writes no count and keeps the line; Jira alone stays exact.
- A comment deleted and one restricted, then a full sync: their authors' edges go and the issue's revision changes.

Needs a simulator serving Jira and Confluence on one port (CONNSIM_URL) and a store:

  rtest-remote.sh --stores neo4j,postgres --sim <ref> --sim-serve jira,confluence \\
    --sim-env CONNSIM_JIRA_ISSUES=80 --sim-env CONNSIM_PAGES=60 --sim-env CONNSIM_PEOPLE=90 \\
    oss <branch> <label> -- tests/integration/graph_db/test_commenters_simulator_gate.py -m integration
"""
from __future__ import annotations

import base64
import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import httpx
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, EntityRelations
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTER_EDGES_ROW_KEY,
    COMMENTERS_BACKFILL_VERSION,
    COMMENTERS_PARTIAL_FIELD,
    MAX_COMMENTERS_PER_RECORD,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.core import org_context
from app.models.entities import RecordType
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    get_entity_access_context,
)
from app.modules.retrieval.person_identity import people_of
from app.modules.retrieval.record_query import engine, evaluate
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.policy import COMMENTERS_NOT_ALL_READ
from app.modules.retrieval.record_query.pushdown import pushdown
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3000)]

logger = logging.getLogger("commenters-sim-gate")
SIM = os.environ.get("CONNSIM_URL", "").rstrip("/")
SA = "svc-pipeshub-sync@simcorp.example.com"
# The connectors reach a site by its Atlassian host name (the address guard refuses loopback); the router below sends
# that name to the simulator once the guard has passed it.
SITE = "http://confluence-sim.atlassian.net"
TS = 1_700_000_000_000
PAGE_TYPES = {RecordType.CONFLUENCE_PAGE.value, RecordType.CONFLUENCE_BLOGPOST.value}
COMMENTS_OFF = {"page_comments": {"operator": "is", "type": "boolean", "value": False},
                "blogpost_comments": {"operator": "is", "type": "boolean", "value": False}}


def _basic(email: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{email}:sim-token".encode()).decode()}


class Sim:
    """The simulator, over HTTP: its REST API as the sync account, and its control routes."""

    def __init__(self) -> None:
        self.http = httpx.AsyncClient(base_url=SIM, timeout=600)

    async def call(self, method: str, path: str, body: Any = None, *, ok: tuple[int, ...] = ()) -> Any:  # noqa: ANN401
        headers = _basic(SA) if path.startswith(("/rest", "/wiki")) else {}
        r = await self.http.request(method, path, json=body, headers=headers)
        if r.status_code >= 400 and r.status_code not in ok:
            raise AssertionError(f"simulator {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.content and r.status_code != 204 else None

    async def mutate(self, *steps: dict[str, Any]) -> list[dict[str, Any]]:
        out = await self.call("POST", "/_sim/jira/mutate", list(steps))
        return out["done"] if isinstance(out, dict) and "done" in out else out

    async def jira_truth(self, keys: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in range(0, len(keys), 50):
            out.update(await self.call("GET", f"/_sim/jira/commenters?keys={','.join(keys[i:i + 50])}"))
        return out

    async def confluence_truth(self, ids: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in range(0, len(ids), 50):
            out.update(await self.call("GET", f"/_sim/confluence/commenters?ids={','.join(ids[i:i + 50])}"))
        return out

    async def issues(self) -> list[dict[str, Any]]:
        """Every issue the sync account is served: id, key, project, reporter, assignee, creator."""
        keys = [p["key"] for p in await self.call("GET", "/rest/api/3/project")]
        out, token = [], None
        while True:
            page = await self.call("POST", "/rest/api/3/search/jql", {
                "jql": f"project in ({', '.join(keys)}) order by id", "fields": ["project", "reporter", "assignee", "creator"], "maxResults": 100,
                **({"nextPageToken": token} if token else {})})
            out += page["issues"]
            token = page.get("nextPageToken")
            if not token:
                return out

    async def jira_readable(self, email: str) -> set[str]:
        return {str(i) for i in (await self.call("GET", f"/_sim/jira/access?email={email}&ids=true"))["jira_ids"]}


class Router:
    """Sends the connectors' Atlassian host names to the simulator, keeping the Host header; refuses every other
    host that is not local, so a test never reaches a real site."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        parts = urlsplit(SIM)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or 80
        self.monkeypatch = monkeypatch

    @staticmethod
    def routes(host: str) -> bool:
        host = (host or "").lower()
        return host.endswith(".atlassian.net") or host in ("api.atlassian.com", "auth.atlassian.com")

    def install(self) -> None:
        router = self
        local = {"127.0.0.1", "localhost", "::1", router.host}
        original_httpx = httpx.AsyncHTTPTransport.handle_async_request

        async def handle(transport: httpx.AsyncHTTPTransport, req: httpx.Request) -> httpx.Response:
            host = req.url.host if router.routes(req.url.host) else req.headers.get("host", "").split(":")[0] or req.url.host
            if router.routes(host):
                req.headers["Host"] = host
                req.url = req.url.copy_with(scheme="http", host=router.host, port=router.port)
            elif host not in local:
                raise ConnectionRefusedError(f"gate: request to {req.url.host} refused (not a simulated host)")
            return await original_httpx(transport, req)

        original_aiohttp = aiohttp.ClientSession._request

        async def request(session: aiohttp.ClientSession, method: str, url: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            text = str(url)
            host = (urlsplit(text).hostname or "").lower()
            if router.routes(host):
                parts = urlsplit(text)
                text = urlunsplit(("http", f"{router.host}:{router.port}", parts.path, parts.query, ""))
                kwargs["headers"] = {**dict(kwargs.pop("headers", None) or {}), "Host": host}
                kwargs.pop("ssl", None)
            elif host and host not in local:
                raise ConnectionRefusedError(f"gate: request to {host} refused (not a simulated host)")
            return await original_aiohttp(session, method, text, **kwargs)

        self.monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
        self.monkeypatch.setattr(aiohttp.ClientSession, "_request", request)


class Producer:
    async def initialize(self) -> None:
        return None

    async def send_message(self, topic: str, payload: Any, key: str | None = None) -> bool:  # noqa: ANN401
        return True

    async def send_messages(self, topic: str, messages: list, **_: Any) -> list[bool]:  # noqa: ANN401
        return [True] * len(messages)

    async def cleanup(self) -> None:
        return None


class Notifications:
    async def publish_notification(self, **_: Any) -> bool:  # noqa: ANN401
        return True


class Org:
    """One org on one store: its users (every human account of the simulated site), its connectors, and reads."""

    def __init__(self, provider: Any, org: str) -> None:  # noqa: ANN401
        self.p, self.org = provider, org
        self.config = InMemoryConfigService()
        self.user_key: dict[str, str] = {}  # email -> user node id
        self.email_of: dict[str, str] = {}  # user node id -> email
        self.processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, provider), self.config)
        self.processor.org_id = org
        self.processor.messaging_producer = Producer()

    async def setup(self, people: list[dict[str, Any]]) -> None:
        await self.config.set_config("/services/platform/settings", {"featureFlags": {"ENABLE_SOFT_DELETE": False}})
        assert await self.p.batch_upsert_nodes([{"id": self.org, "name": "Gate", "accountType": "enterprise",
                                                 "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
                                               collection=CollectionNames.ORGS.value)
        for person in [*people, {"email": SA, "display_name": "Sync"}]:
            email = person["email"].lower()
            key = f"u-{uuid.uuid4().hex[:12]}"
            assert await self.p.batch_upsert_nodes([{
                "id": key, "userId": f"user-{key}", "orgId": self.org, "email": email, "fullName": person["display_name"],
                "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}], collection=CollectionNames.USERS.value)
            assert await self.p.batch_create_edges([{
                "from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.org,
                "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                "createdAtTimestamp": TS, "updatedAtTimestamp": TS}], collection=CollectionNames.BELONGS_TO.value)
            with contextlib.suppress(Exception):
                await self.p.add_user_to_all_team(self.org, key)
            self.user_key[email], self.email_of[key] = key, email

    async def add_connector(self, kind: str, *, base_url: str, indexing: dict[str, Any] | None = None,
                            sync: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        app_id = f"{kind.lower()}-{uuid.uuid4().hex[:8]}"
        await self.config.set_config(f"/services/connectors/{app_id}/config", {
            "auth": {"authType": "API_TOKEN", "baseUrl": base_url, "email": SA, "apiToken": "sim-token"},
            "credentials": {}, "filters": {"sync": {"values": sync or {}}, "indexing": {"values": indexing or {}}}})
        assert await self.p.batch_upsert_nodes([{
            "id": app_id, "orgId": self.org, "name": kind, "type": kind, "appGroup": "Atlassian", "scope": "team",
            "permissionModel": "RECORD_LEVEL", "isActive": True, "isConfigured": True, "isAuthenticated": True,
            "authType": "API_TOKEN", "createdBy": "it-admin", "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
            collection=CollectionNames.APPS.value)
        # Every member uses the connector, as the access read of a question finds it (``get_entity_access_context``).
        assert await self.p.batch_create_edges([{
            "from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": app_id,
            "to_collection": CollectionNames.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": TS,
            "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for key in self.email_of],
            collection=CollectionNames.USER_APP_RELATION.value)
        cls = JiraConnector if kind == Connectors.JIRA.value else ConfluenceConnector
        connector = cls(logger, self.processor, GraphDataStore(logger, self.p), self.config, app_id, "team", "it-admin")

        async def notify(**_: Any) -> None:  # noqa: ANN401
            return None

        connector.notify = notify
        connector._notification_service = Notifications()
        await connector.init()
        return connector

    async def full_sync(self, connector: Any) -> None:  # noqa: ANN401
        """A full sync as the platform runs one: sync points forgotten, then what the sync did not see is unlinked."""
        app_id = connector.connector_id
        # A full sync of its own: what an earlier one left to retry is not this one's (the set is the test's, see ``org``).
        sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.clear()
        await self.p.delete_sync_points_by_connector_id(connector_id=app_id)
        processor, seen = _begin_full_sync_run(connector, app_id)
        try:
            await connector.run_sync()
            await _unlink_what_full_sync_missed(connector, app_id, self.p, logger, seen)
        finally:
            with contextlib.suppress(Exception):
                processor.end_full_sync_run(app_id, seen)
        for doc in await self.records(app_id):
            await self.p.update_node(doc["id"], CollectionNames.RECORDS.value, {
                "indexingStatus": "COMPLETED", "virtualRecordId": doc.get("virtualRecordId") or f"vr-{doc['id']}"})

    async def records(self, app_id: str) -> list[dict[str, Any]]:
        docs = await self.p.get_nodes_by_filters(CollectionNames.RECORDS.value, {"connectorId": app_id})
        return [{**d, "id": d.get("id") or d.get("_key")} for d in docs
                if not d.get("isDeleted") and not d.get("isPlaceholder")]

    async def explain(self, email: str, apps: list[str], *where: dict[str, Any]) -> dict[str, Any]:
        """The parts of a question's answer that say why it counted what it did: notes, lines and unjudged records."""
        result = await run_record_query(self.p, await self.context(email),
                                        RecordQuery.model_validate({"where": list(where), "limit": 50}),
                                        deadline_seconds=120, apps=apps, people_and_companies=True)
        context = await self.context(email)
        resolved = await engine.resolve_people(self.p, context, RecordQuery.model_validate({"where": list(where)}))
        pushed = pushdown(resolved)
        found = await self.p.get_record_query_candidates(self.org, connector_ids=sorted(apps), pushdown=pushed,
                                                         scan_cap=engine.PROBE_SCAN_CAP,
                                                         within=engine.candidate_filters(context.row_scopes))
        rows = []
        if found.keys:
            proof = await engine.admit(self.p, context, [k.id for k in found.keys][:5])
            rows = [{"id": r.get("_key"), "people": r.get("people"), "count": r.get(COMMENTER_COUNT_FIELD),
                     "edges": r.get(COMMENTER_EDGES_ROW_KEY), "type": r.get("recordType"),
                     "connector": r.get("connectorName"),
                     "verdict": evaluate._commenter(r, set(resolved.where[0].person.ids), missing=None).value}
                    for r in (await self.p.get_record_query_rows(self.org, admitted=proof, pushdown=pushed)
                              if proof.ids else [])]
        return {"notes": result.notes, "not_exact": result.not_exact, "unknown": result.unknown, "rows": rows,
                "roles_unchecked": result.roles_unchecked, "unjudged": result.unjudged, "stopped": result.stopped,
                "pushed": dict(pushed), "candidates": [k.id for k in found.keys][:5], "row_scopes": context.row_scopes}

    async def marked(self, email: str, apps: list[str], *where: dict[str, Any]) -> list[tuple[Any, ...]]:
        """The records the commenter probe of this question finds and the asker opens, as the record query runs it: what
        keeps the commenter line."""
        context = await self.context(email)
        query = RecordQuery.model_validate({"where": list(where), "limit": 50})
        pushed = engine._probe_pushdown(query, {"TICKET"}, COMMENTERS_PARTIAL_FIELD)
        found = await self.p.get_record_query_candidates(self.org, connector_ids=sorted(apps), pushdown=pushed,
                                                         scan_cap=engine.PROBE_SCAN_CAP,
                                                         within=engine.candidate_filters(context.row_scopes))
        ids = [k.id for k in found.keys]
        admitted = (await engine.admit(self.p, context, ids)).ids if ids else []
        docs = [await self.doc(i) for i in admitted[:5]]
        return [(len(ids), len(admitted))] + [(d.get("recordType"), d.get("externalRecordId"), d.get("connectorId"),
                                              d.get(COMMENTERS_PARTIAL_FIELD), d.get(COMMENTER_COUNT_FIELD)) for d in docs]

    async def stream(self, connector: Any, external_id: str) -> str:  # noqa: ANN401
        """The record's text as indexing streams it (which is when Confluence writes commenters)."""
        record = await self.processor.get_record_by_external_id(connector.connector_id, external_id)
        assert record is not None, external_id
        with streaming_for_indexing():
            response = await connector.stream_record(record)
            chunks = [c async for c in response.body_iterator]
        return b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks).decode()

    async def commenters(self, record_id: str) -> set[str]:
        """Emails of the users the record's COMMENTED_BY edges name (another target is kept as its node id)."""
        edges = await self.p.get_edges_from_node(f"{CollectionNames.RECORDS.value}/{record_id}",
                                                 CollectionNames.ENTITY_RELATIONS.value, raise_on_error=True)
        out = set()
        for e in edges:
            if e.get("edgeType") != EntityRelations.COMMENTED_BY.value:
                continue
            target = str(e.get("_to") or e.get("to_id") or "")
            key = target.split("/", 1)[-1]
            out.add(self.email_of.get(key, target))
        return out

    async def doc(self, record_id: str) -> dict[str, Any]:
        return await self.p.get_document(record_id, CollectionNames.RECORDS.value) or {}

    async def context(self, email: str) -> EntityAccessContext:
        """What the asker can reach, read from the store as a request reads it."""
        return await get_entity_access_context(self.p, org_id=self.org, user_id=f"user-{self.user_key[email.lower()]}")

    async def ask(self, email: str, apps: list[str], *where: dict[str, Any]) -> tuple[int, bool, set[str]]:
        """(total, whether the commenter line was said, record ids of the rows) of a question asked as ``email``, under a
        policy that shows people (without it a row carries no person, so no person condition can match)."""
        result = await run_record_query(self.p, await self.context(email),
                                        RecordQuery.model_validate({"where": list(where), "limit": 50}),
                                        deadline_seconds=120, apps=apps, people_and_companies=True)
        rows = {str(r.get("record_id")) for r in result.rows}
        return result.total, COMMENTERS_NOT_ALL_READ in result.not_exact, rows


def _accounts(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The people among truth entries: every account but an app, which is nobody."""
    return [e for e in entries if e["account_type"] != "app"]


def _matches(got: set[str], entries: list[dict[str, Any]]) -> bool:
    """Whether the edges name exactly these people: the members by email, and one more edge for each account with no
    address (a deleted account, a customer), which links to a person node."""
    people = _accounts(entries)
    return {g for g in got if "@" in g} == _people_in(people) and len(got) == len(people)


def _as_confluence_links(truth: dict[str, Any], inactive: set[str]) -> dict[str, Any]:
    """The Confluence truth as the connector can link it: a comment names its author by account id alone, and the
    user sync reads active accounts only, so a deactivated account's comment links to a person with no address."""
    return {k: v and {**v, "commenters": [{**e, "email": ""} if e["account_id"] in inactive else e
                                          for e in v["commenters"]]} for k, v in truth.items()}


def _people_in(entries: list[dict[str, Any]]) -> set[str]:
    """Emails of the people among truth entries (an app is nobody)."""
    return {e["email"].lower() for e in entries if e["account_type"] != "app" and e["email"]}


def _commenter(uk: str) -> dict[str, Any]:
    return {"person": {"role": "commenter", "ids": [uk]}}


@pytest.fixture(params=["neo4j", "postgres"])
async def org(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    if not SIM:
        pytest.skip("set CONNSIM_URL to a simulator serving jira and confluence (rtest-remote.sh --sim)")
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    Router(monkeypatch).install()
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
            org_id = f"org-gate-{uuid.uuid4().hex[:10]}"

            async def wipe() -> None:
                await provider.client.execute_query(
                    "MATCH (n) WHERE n.orgId = $org OR (n:Organization AND n.id = $org) DETACH DELETE n",
                    parameters={"org": org_id})
            stack.push_async_callback(wipe)
        with org_context.for_org(org_id, job="commenters-sim-gate"):
            yield Org(provider, org_id)


async def test_jira_and_confluence_commenters_equal_the_simulators_truth(
    org: Org, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    people = [p for p in await sim.call("GET", "/_sim/users?detail=true") if p["email"] and p["account_type"] != "app"]
    await sim.mutate(*({"op": "user_email", "user": p["email"], "visible": True} for p in people))
    humans = [p for p in people if p["active"] and p["account_type"] == "atlassian"]
    by_email = {p["email"].lower(): p for p in people}
    inactive = {p["account_id"] for p in people if not p["active"]}
    await org.setup(people)

    # ---- the Jira world: the cases made at the source before the first sync -----------------------------------
    issues = await sim.issues()
    by_project: dict[str, list[dict[str, Any]]] = {}
    for i in issues:
        by_project.setdefault(i["fields"]["project"]["key"], []).append(i)
    projects = sorted((k for k, v in by_project.items() if v), key=lambda k: -len(by_project[k]))
    assert len(projects) >= 2, f"the gate needs two projects with issues; the site has {projects}"
    readers = {p["email"].lower(): await sim.jira_readable(p["email"]) for p in humans}
    # Project A: its capped issue opened by some people and not by others; project B: one of its issues opened by a
    # reader of the capped issue.
    choice = None
    for a_key in projects:
        for capped in by_project[a_key]:
            can = [e for e, ids in readers.items() if str(capped["id"]) in ids]
            if not can or len(can) == len(readers):
                continue
            for b_key in projects:
                reader = next((e for e in can if b_key != a_key
                               and any(str(i["id"]) in readers[e] for i in by_project[b_key])), None)
                if reader:
                    choice = (a_key, capped, b_key, reader)
                    break
            if choice:
                break
        if choice:
            break
    assert choice, ("the gate needs an issue some people open and others do not, and another project its reader opens",
                    {k: [len([e for e, ids in readers.items() if str(i["id"]) in ids]) for i in by_project[k][:3]]
                     for k in projects})
    a_key, capped, b_key, reader = choice
    sa_groups = await sim.call("GET", f"/rest/api/3/user/groups?accountId="
                                      f"{(await sim.call('GET', '/rest/api/3/myself'))['accountId']}")
    group = next(g["name"] for g in sa_groups if g["name"].startswith("jira-"))

    truth0 = await sim.jira_truth([i["key"] for i in issues])
    anywhere = set().union(*(_people_in(t["open"]) | _people_in(t["restricted_only"]) for t in truth0.values() if t))
    roles_of = {i["key"]: {(i["fields"].get(f) or {}).get("emailAddress", "").lower()
                           for f in ("reporter", "assignee", "creator")} for i in issues}
    quiet = [p for p in humans if p["email"].lower() not in anywhere]
    assert len(quiet) >= 4, "the gate needs people who have not commented yet"
    restricted_person, deleted_person, restricted_later, internal_person = quiet[:4]
    hushed = next(i for i in by_project[b_key][::-1] if restricted_person["email"].lower() not in roles_of[i["key"]])
    edited = by_project[b_key][0]
    app = (await sim.mutate({"op": "app_account", "name": "Build Robot"}))[0]["account_id"]
    fifty_one = [p for p in humans if p["email"].lower() != restricted_person["email"].lower()][:51]
    assert len(fifty_one) == 51, "the gate needs 51 active people (CONNSIM_PEOPLE)"
    steps: list[dict[str, Any]] = [{"op": "comment", "issue": capped["key"], "author": p["account_id"]} for p in fifty_one]
    steps += [
        {"op": "comment", "issue": hushed["key"], "author": restricted_person["account_id"], "visibility": ["group", group]},
        {"op": "comment", "issue": hushed["key"], "author": restricted_person["account_id"], "visibility": ["role", "Developers"]},
        {"op": "comment", "issue": hushed["key"], "author": internal_person["account_id"], "internal": True},
        {"op": "comment", "issue": hushed["key"], "author": app},
    ]
    await sim.mutate(*steps)
    delete_me = (await sim.mutate({"op": "comment", "issue": edited["key"], "author": deleted_person["account_id"]}))[0]
    restrict_me = (await sim.mutate({"op": "comment", "issue": edited["key"], "author": restricted_later["account_id"]}))[0]

    # ---- 1. Stored before the connector wrote commenters: "at least" until the backfill's stamp ---------------
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset())
    # One Jira connector per project, so a question is scoped to a project by its source.
    ja, jb = [await org.add_connector(Connectors.JIRA.value, base_url=SITE,
                                      sync={"project_keys": {"operator": "in", "type": "list", "value": [key]}})
              for key in (a_key, b_key)]
    A, B = [ja.connector_id], [jb.connector_id]
    issues = [i for i in issues if i["fields"]["project"]["key"] in (a_key, b_key)]

    async def sync_jira() -> None:
        for connector in (ja, jb):
            await org.full_sync(connector)

    async def jira_records() -> dict[str, dict[str, Any]]:
        return {d["externalRecordId"]: d for app in (*A, *B) for d in await org.records(app) if d.get("recordType") == "TICKET"}

    await sync_jira()
    for connector_id, key in ((A[0], a_key), (B[0], b_key)):
        held = {d["externalRecordId"] for d in await org.records(connector_id) if d.get("recordType") == "TICKET"}
        assert held == {str(i["id"]) for i in by_project[key]}, (key, len(held))
    stored = await jira_records()
    assert stored and all(COMMENTER_COUNT_FIELD not in d or d[COMMENTER_COUNT_FIELD] is None for d in stored.values())
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", frozenset({Connectors.JIRA, Connectors.CONFLUENCE}))
    some = fifty_one[-1]["email"].lower()
    assert (await org.ask(SA, B, _commenter(org.user_key[some])))[1] is True, "before the stamp"
    for connector in (ja, jb):
        backfill = await connector._commenter_backfill().run()
        assert backfill.done, backfill
    stamps = await org.p.get_commenter_backfill_stamps(org.org, [*A, *B])
    assert stamps == dict.fromkeys((*A, *B), COMMENTERS_BACKFILL_VERSION), stamps

    async def check_jira(stage: str) -> dict[str, Any]:
        truth = await sim.jira_truth([i["key"] for i in issues])
        records = await jira_records()
        partial = []
        for issue in issues:
            entries = truth[issue["key"]]["open"]
            want = _accounts(entries)
            doc = records[str(issue["id"])]
            got = await org.commenters(doc["id"])
            stored_doc = await org.doc(doc["id"])
            assert stored_doc.get(COMMENTER_COUNT_FIELD) == len(want), (stage, issue["key"], want, sorted(got))
            if len(want) <= MAX_COMMENTERS_PER_RECORD:
                assert _matches(got, entries), (stage, issue["key"], want, sorted(got))
                assert stored_doc.get(COMMENTERS_PARTIAL_FIELD) is False, (stage, issue["key"])
            else:
                assert len(got) == MAX_COMMENTERS_PER_RECORD and {g for g in got if "@" in g} <= _people_in(want)
                assert stored_doc.get(COMMENTERS_PARTIAL_FIELD) is True, (stage, issue["key"])
                partial.append(issue["key"])
        assert partial == [capped["key"]], (stage, partial)
        return {"truth": truth, "records": records}

    seen = await check_jira("backfill")
    await sync_jira()
    seen = await check_jira("full sync")
    truth, records = seen["truth"], seen["records"]

    # ---- 2. Restricted only, an internal note, an app: nobody -------------------------------------------------
    hushed_doc = records[str(hushed["id"])]
    hushed_truth = truth[hushed["key"]]
    for person in (restricted_person, internal_person):
        email = person["email"].lower()
        assert email in _people_in(hushed_truth["restricted_only"]) and email not in _people_in(hushed_truth["open"])
        assert email not in await org.commenters(hushed_doc["id"])
    assert app in {e["account_id"] for e in hushed_truth["open"]}
    assert (await org.doc(hushed_doc["id"]))[COMMENTER_COUNT_FIELD] == len(_accounts(hushed_truth["open"]))
    assert _matches(await org.commenters(hushed_doc["id"]), hushed_truth["open"])
    text = await org.stream(jb, str(hushed["id"]))
    for person in (restricted_person, internal_person):
        assert person["display_name"] not in text, person["account_id"]
        uk = org.user_key[person["email"].lower()]
        # Scoped to project B, which holds no record past the cap (project A's capped issue would say "at least").
        total, said, rows = await org.ask(SA, B, _commenter(uk))
        assert (total, said) == (0, False), (person["account_id"], total, said, await org.marked(SA, B, _commenter(uk)))
        total, said, rows = await org.ask(SA, B, {"person": {"ids": [uk]}})
        assert said is False and hushed_doc["id"] not in rows, (person["account_id"], said)

    # ---- 3. The cap, and the scope of "at least" --------------------------------------------------------------
    capped_doc = records[str(capped["id"])]
    linked = await org.commenters(capped_doc["id"])
    beyond = sorted(_people_in(truth[capped["key"]]["open"]) - linked)
    assert beyond, "the 51-commenter issue links every commenter"
    named = beyond[0]
    uk = org.user_key[named]

    # Who opens what in PipesHub, by its own access check: the commenter line and the counts are judged over that.
    # Jira's own answer (the simulator's access oracle) is compared too, and a difference is reported, not judged:
    # access parity has its own harness.
    record_of = {str(i["id"]): records[str(i["id"])]["id"] for i in issues}
    issue_of = {rid: ext for ext, rid in record_of.items()}
    opens: dict[str, set[str]] = {}
    for email in readers:
        user_id = f"user-{org.user_key[email]}"
        admitted = await org.p.filter_accessible_record_ids(sorted(record_of.values()), user_id, org.org)
        opens[email] = {issue_of[r] for r in admitted}
    differ = {e: len((opens[e] ^ readers[e]) & set(record_of)) for e in readers if (opens[e] ^ readers[e]) & set(record_of)}
    logger.warning("gate.jira_access_differs people=%d issues=%d", len(differ), sum(differ.values()))

    def truth_count(email: str, project: str, reader: str) -> int:
        return sum(1 for i in by_project[project] if email in _people_in(truth[i["key"]]["open"])
                   and str(i["id"]) in opens[reader])

    reader = next((e for e in opens if str(capped["id"]) in opens[e]
                   and any(str(i["id"]) in opens[e] for i in by_project[b_key])), None)
    assert reader, "the gate needs a member who opens the capped issue and an issue of the other project"
    # A named commenter of the capped issue also on an issue of B the reader opens, so B's answer is not a trivial zero.
    b_target = next(i for i in by_project[b_key] if str(i["id"]) in opens[reader])
    await sim.mutate({"op": "comment", "issue": b_target["key"], "author": by_email[named]["account_id"]})
    await sync_jira()
    truth = (await check_jira("after one more comment"))["truth"]
    total, said, _ = await org.ask(reader, B, _commenter(uk))
    if not (said is False and total == truth_count(named, b_key, reader) >= 1):
        target = records[str(b_target["id"])]["id"]
        seen = await org.p.filter_accessible_record_ids([target], f"user-{org.user_key[reader]}", org.org)
        raise AssertionError(("B", total, said, truth_count(named, b_key, reader), named in await org.commenters(target),
                              bool(seen), (await org.ask(SA, B, _commenter(uk)))[:2],
                              (await org.ask(reader, B, {"person": {"ids": [uk]}}))[:2],
                              (await org.ask(reader, B, {"field": "record_type", "in": ["TICKET"]}))[:2],
                              await org.explain(reader, B, _commenter(uk)),
                              [(p.member, sorted(p.ids)) for p in await people_of(org.p, org.org, [uk])], uk, target))
    total, said, _ = await org.ask(reader, A, _commenter(uk))
    assert said is True and total <= truth_count(named, a_key, reader), (total, said)
    total, said, _ = await org.ask(reader, A, {"person": {"ids": [uk]}})
    assert said is True
    total, said, _ = await org.ask(reader, A, {"person": {"role": "assignee", "ids": [uk]}})
    assert said is False, "the assignee role carries the commenter line"
    outsider = next((e for e in opens if str(capped["id"]) not in opens[e]), None)
    assert outsider, "the gate needs a member who cannot open the capped issue"
    total, said, _ = await org.ask(outsider, A, _commenter(uk))
    assert said is False and total == truth_count(named, a_key, outsider), (outsider, total, said)

    # ---- 4. Confluence: commenters at indexing, a page not streamed, comments not indexed ----------------------
    confluence = await org.add_connector(Connectors.CONFLUENCE.value, base_url=SITE)
    conf_id = confluence.connector_id
    pages = [d for d in await org.records(conf_id) if d.get("recordType") in PAGE_TYPES]
    assert not pages
    await org.full_sync(confluence)
    assert (await org.p.get_commenter_backfill_stamps(org.org, [conf_id])).get(conf_id) == COMMENTERS_BACKFILL_VERSION
    pages = [d for d in await org.records(conf_id) if d.get("recordType") in PAGE_TYPES]
    ctruth = _as_confluence_links(await sim.confluence_truth([d["externalRecordId"] for d in pages]), inactive)
    commented = [d for d in pages if ctruth[d["externalRecordId"]] and ctruth[d["externalRecordId"]]["commenters"]]
    assert len(commented) >= 3, "the gate needs three commented pages (CONNSIM_PAGES)"
    held_back, app_page = commented[0], commented[1]
    conf_app = (await sim.call("POST", "/_sim/confluence/app-accounts", {"name": "Page Robot"}))["accountId"]
    await sim.call("POST", "/_sim/confluence/comments", {"page": app_page["externalRecordId"], "author": conf_app})
    # The inline comment's author is a Confluence user (a commenter elsewhere), not on this page yet: the simulator does
    # not check an author's access, and the sync links only the accounts its user sync read.
    on_app_page = _people_in(ctruth[app_page["externalRecordId"]]["commenters"])
    gone_email = sorted({e for d in commented for e in _people_in(ctruth[d["externalRecordId"]]["commenters"])}
                        - on_app_page)[0]
    gone_person = by_email[gone_email]
    gone = await sim.call("POST", "/_sim/confluence/comments", {"page": app_page["externalRecordId"],
                                                                 "author": gone_person["account_id"], "location": "inline"})
    for d in pages:
        if d["id"] != held_back["id"]:
            await org.stream(confluence, d["externalRecordId"])
    ctruth = _as_confluence_links(await sim.confluence_truth([d["externalRecordId"] for d in pages]), inactive)
    for d in pages:
        stored_doc = await org.doc(d["id"])
        if d["id"] == held_back["id"]:
            assert stored_doc.get(COMMENTER_COUNT_FIELD) is None and stored_doc.get(COMMENTERS_PARTIAL_FIELD) is True
            continue
        entries = ctruth[d["externalRecordId"]]["commenters"]
        got = await org.commenters(d["id"])
        assert stored_doc.get(COMMENTER_COUNT_FIELD) == len(_accounts(entries)), (d["externalRecordId"], entries, got)
        if not _matches(got, entries):
            others = [await org.p.get_document(g.split("/", 1)[1], CollectionNames.PEOPLE.value) for g in got if "@" not in g]
            raise AssertionError((d["externalRecordId"], sorted(_people_in(_accounts(entries)) - got),
                                  sorted(g for g in got if "@" in g and g not in _people_in(entries)),
                                  [{k: o.get(k) for k in ("email", "fullName", "sourceUserId", "externalId")} for o in others if o],
                                  [(e["account_type"], e["locations"], bool(e["email"])) for e in entries]))
        assert stored_doc.get(COMMENTERS_PARTIAL_FIELD) is False, d["externalRecordId"]
    assert conf_app in {e["account_id"] for e in ctruth[app_page["externalRecordId"]]["commenters"]}
    assert gone_person["email"].lower() in await org.commenters(app_page["id"])
    asker = SA
    anyone = org.user_key[sorted(_people_in(ctruth[held_back["externalRecordId"]]["commenters"]))[0]]
    assert (await org.ask(asker, [conf_id], {"person": {"ids": [anyone]}}))[1] is True, "a page not streamed yet"
    assert (await org.ask(asker, B, _commenter(uk)))[1] is False, "Jira alone"
    await org.stream(confluence, held_back["externalRecordId"])
    assert _matches(await org.commenters(held_back["id"]), ctruth[held_back["externalRecordId"]]["commenters"])
    assert (await org.ask(asker, [conf_id], {"person": {"ids": [anyone]}}))[1] is False, "every page streamed"

    # A comment removed at the source: the next stream takes its author out.
    await sim.call("DELETE", f"/wiki/api/v2/inline-comments/{gone['id']}")
    await org.full_sync(confluence)
    await org.stream(confluence, app_page["externalRecordId"])
    assert gone_person["email"].lower() not in await org.commenters(app_page["id"])

    # A page the sync account loses sight of (a read restriction that leaves it out): the next full sync drops it, so
    # none of its commenters is counted and the answer stays exact.
    veiled = next(d for d in commented[2:] if d["id"] not in (held_back["id"], app_page["id"]))
    await sim.call("PUT", f"/wiki/rest/api/content/{veiled['externalRecordId']}/restriction",
                   [{"operation": "read", "restrictions": {"user": [{"accountId": gone_person["account_id"]}]}}])
    assert (await sim.confluence_truth([veiled["externalRecordId"]]))[veiled["externalRecordId"]]["served"] is False
    await org.full_sync(confluence)
    veiled_doc = await org.doc(veiled["id"])
    assert not veiled_doc or veiled_doc.get("isDeleted") is True, "a page the sync account cannot see is kept"
    assert not await org.commenters(veiled["id"])
    assert (await org.ask(asker, [conf_id], {"person": {"ids": [anyone]}}))[1] is False, "a hidden page"

    off = await org.add_connector(Connectors.CONFLUENCE.value, base_url=SITE, indexing=COMMENTS_OFF)
    await org.full_sync(off)
    for d in [d for d in await org.records(off.connector_id) if d.get("recordType") in PAGE_TYPES][:10]:
        await org.stream(off, d["externalRecordId"])
        assert (await org.doc(d["id"])).get(COMMENTER_COUNT_FIELD) is None, d["externalRecordId"]
    assert (await org.ask(asker, [off.connector_id], {"person": {"ids": [anyone]}}))[1] is True, "comments off"
    assert (await org.ask(asker, B, _commenter(uk)))[1] is False, "Jira alone, comments off elsewhere"

    # ---- 5. A comment deleted and one restricted, then a full sync: their edges go ----------------------------
    edited_doc = records[str(edited["id"])]
    before = await org.commenters(edited_doc["id"])
    revision = (await org.doc(edited_doc["id"])).get("externalRevisionId")
    assert {deleted_person["email"].lower(), restricted_later["email"].lower()} <= before
    await sim.call("DELETE", f"/rest/api/3/issue/{edited['key']}/comment/{delete_me['comment']}")
    await sim.call("PUT", f"/rest/api/3/issue/{edited['key']}/comment/{restrict_me['comment']}", {
        "body": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "x"}]}]},
        "visibility": {"type": "group", "value": group}})
    await sync_jira()
    after = await org.commenters(edited_doc["id"])
    assert after == before - {deleted_person["email"].lower(), restricted_later["email"].lower()}, sorted(after ^ before)
    assert (await org.doc(edited_doc["id"])).get("externalRevisionId") != revision
    await check_jira("after the delete and the restriction")
