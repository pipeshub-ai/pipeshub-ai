# pyright: ignore-file

"""Jira Cloud against the connectors-simulator: who may see which issue, as Jira decides it.

The simulator serves Jira Cloud's REST API (issues, attachments, comments, permission schemes, project roles,
groups, issue security levels) and an oracle: ``/_sim/jira/access?email=..&ids=true`` lists the issue ids Jira
shows that person (``jira_ids``), and ``not_syncable_ids`` the ones the connector's account cannot read itself.
Jira's rule, not the connector's: the comparison then says whether PipesHub serves each person exactly that.

Every probed person is a PipesHub account with the Jira user's e-mail, logged in, and lists the connector's
records in the Knowledge Hub; a few listed and unlisted records are also opened (``GET
/api/v1/knowledgeBase/record/:id``), so a listing that disagrees with the access check fails too. The creator
of the connector reaches what the connector's Jira account reaches. The differences:

  LEAK         a person lists an issue (or its attachment or comment) Jira does not show them
  DENIED       Jira shows a person an issue (or its attachment) the connector can read, PipesHub does not list it
  MISSING      an issue in the sync's scope the connector's account can read has no live record
  STALE        a record of an issue that is gone, or outside the sync's scope, is still listed for someone
  DUPLICATE    two live records for one issue, attachment or comment
  OPEN         opening a record disagrees with the listing (listed but refused, or unlisted but opened)
  UNSETTLED    opening a record answered neither 200 nor a refusal (a 5xx, an expired login)

Only reserved example domains (``*.example.com`` and the like) get accounts: a simulated site can hold real
people, and nothing here may reach them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import pytest
import pytest_asyncio
import local_auth
import requests
from config import MONGO_DB_NAME, MONGO_URI, TEST_USER_PASSWORD
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, _wait_for_graph_user, source_user_account
from helper.source_credentials import source_unavailable
from pymongo import MongoClient
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

from app.config.constants.arangodb import AppStatus

logger = logging.getLogger("jira-sim")

SIM_URL_ENV = "JIRA_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("JIRA_SIM_SYNC_TIMEOUT_SEC", "1800"))
SETTLE_TIMEOUT_SEC = int(os.getenv("JIRA_SIM_SETTLE_TIMEOUT_SEC", "120"))
SYNC_POLL_SEC = 5
SETTLE_POLL_SEC = 10
# The people the parity checks probe: at least this many simulated people with accounts, plus the connector's
# account, a PipesHub user who is not on the site, and the creator.
PEOPLE = int(os.getenv("JIRA_SIM_PEOPLE", "16"))
OPENS_PER_PERSON = 3
LIST_CONCURRENCY = 4
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example")
MANUAL_INDEXING = {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}


def is_example(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_DOMAINS)


def project_filter(operator: str, keys: list[str]) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": sorted(keys)}


def date_filter(after: Optional[int] = None, before: Optional[int] = None) -> dict[str, Any]:
    return {"type": "datetime", "operator": "is_before" if after is None else "is_after",
            "value": {"start": after, "end": before}}


def adf(text: str) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


def _patient(call: Callable[[], Any]) -> Any:
    """``call()``, again while the shared stack's API rate limit answers 429 (as a response or a client error)."""
    for attempt in range(8):
        try:
            result = call()
        except PipeshubClientError as exc:
            if "429" not in str(exc) or attempt == 7:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        if not isinstance(result, requests.Response) or result.status_code != 429 or attempt == 7:
            return result
        time.sleep(float((result.json().get("error") or {}).get("retryAfter") or 5) + attempt)
    raise AssertionError("unreachable")


class JiraSim:
    """The simulator: its control API (``/_sim/...``, never faulted) and Jira's REST API as the sync account."""

    def __init__(self, base_url: str, email: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = requests.Session()
        self.vendor_auth = (email, token)
        self.email = email.lower()

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None, timeout=120)
        if resp.status_code == 404 and path.startswith("/_sim/jira/mutate"):
            pytest.skip("the simulator at this commit has no /_sim/jira/mutate")
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def jira(self, method: str, path: str, *, ok: Iterable[int] = (200, 201, 204), **kwargs: Any) -> Any:
        """Jira's own REST API, as the connector's account."""
        kwargs.setdefault("headers", {}).setdefault("Accept", "application/json")
        for attempt in range(5):
            resp = self.http.request(method, f"{self.base_url}{path}", auth=self.vendor_auth, timeout=120, **kwargs)
            if resp.status_code != 429:
                break
            time.sleep(float(resp.headers.get("Retry-After") or 2 ** attempt))
        assert resp.status_code in tuple(ok), f"Jira {method} {path}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else None

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/jira/expected", ids="true")

    def access(self, email: str) -> dict[str, Any]:
        return self.call("GET", "/_sim/jira/access", email=email, ids="true")

    def mutate(self, *ops: dict[str, Any]) -> list[dict[str, Any]]:
        return self.call("POST", "/_sim/jira/mutate", list(ops))

    def people(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/users", detail="true")


@dataclass
class Viewer:
    """Someone who lists and opens records: a probed account, or the connector's creator (the admin client)."""

    email: str
    get: Callable[..., requests.Response]
    expect_as: str  # whose Jira view this person should get (the creator gets the connector account's)
    category: str = ""


@dataclass
class World:
    """One snapshot of the source: the oracle's issue index, keyed so records can be checked against it."""

    issues: dict[str, dict[str, Any]]  # issue id -> ticket_index entry (key, project, files, comments, ...)
    file_issue: dict[str, str] = field(default_factory=dict)  # attachment id -> issue id
    comment_issue: dict[str, str] = field(default_factory=dict)  # comment id -> issue id

    @classmethod
    def read(cls, sim: JiraSim) -> "World":
        index = sim.expected()["ticket_index"]
        world = cls(issues=index)
        for iid, t in index.items():
            t["project"] = t["key"].rsplit("-", 1)[0]
            for f in t.get("files") or []:
                world.file_issue[str(f["id"])] = iid
            for c in t.get("comments") or []:
                world.comment_issue[str(c["id"])] = iid
        return world


def pick_projects(sim: JiraSim, patterns: Optional[Iterable[str]] = None) -> dict[str, str]:
    """The smallest live project of each access pattern (``pattern -> key``), plus the smallest project with issue
    security levels under ``secured``. The pattern of a project comes from the oracle's ``explain``."""
    world = World.read(sim)
    by_project: dict[str, list[str]] = defaultdict(list)
    for iid, t in world.issues.items():
        by_project[t["project"]].append(iid)
    sample = [ids[0] for ids in by_project.values()]
    explained = sim.call("GET", "/_sim/jira/access", email=sim.email, explain=",".join(sample))["explain"]
    smallest: dict[str, str] = {}
    for x in explained.values():
        pattern, key = x["pattern"], x["project"]
        if pattern and (pattern not in smallest or len(by_project[key]) < len(by_project[smallest[pattern]])):
            smallest[pattern] = key
    secured = [p for p, ids in by_project.items() if any(world.issues[i]["level"] for i in ids)]
    if secured:
        smallest["secured"] = min(secured, key=lambda p: len(by_project[p]))
    if patterns is not None:
        smallest = {p: k for p, k in smallest.items() if p in set(patterns)}
    return smallest


class JiraSimWorld:
    """One test's connector over the simulator, and the comparison of what PipesHub serves with what Jira shows."""

    def __init__(self, sim: JiraSim, client: PipeshubClient, graph: Any, people: list[Viewer]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.people = people
        self.connector_id: Optional[str] = None
        self.scope_keys: set[str] = set()
        self.in_scope: Callable[[dict[str, Any]], bool] = lambda issue: True
        self._undo: list[Callable[[], Any]] = []
        self.known_seen: list[dict[str, Any]] = []

    # ---- the connector -------------------------------------------------------------------------------

    async def start(self, projects: Iterable[str], *, filters: Optional[dict[str, Any]] = None,
                    indexing: Optional[dict[str, Any]] = None) -> Optional[str]:
        self.scope_keys = set(projects)
        values = {"project_keys": project_filter("in", sorted(self.scope_keys)), **(filters or {})}
        config = {
            "auth": {"authType": "API_TOKEN", "baseUrl": connector_base_url(), "email": self.sim.vendor_auth[0],
                     "apiToken": self.sim.vendor_auth[1]},
            "filters": {"sync": {"values": values}, "indexing": indexing or MANUAL_INDEXING},
        }
        instance = self.client.create_connector(
            connector_type="Jira", instance_name=f"jira-sim-{uuid.uuid4().hex[:8]}", scope="team", config=config,
            auth_type="API_TOKEN")
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def set_filters(self, projects: Iterable[str], *, filters: Optional[dict[str, Any]] = None,
                          indexing: Optional[dict[str, Any]] = None,
                          in_scope: Optional[Callable[[dict[str, Any]], bool]] = None) -> Optional[str]:
        """New sync filters (the connector must be off to take them), then a full sync."""
        self.scope_keys = set(projects)
        self.in_scope = in_scope or (lambda issue: True)
        values = {"project_keys": project_filter("in", sorted(self.scope_keys)), **(filters or {})}
        await self._wait_idle()
        _patient(lambda: self.client.toggle_sync(self.connector_id, enable=False))
        _patient(lambda: self.client.update_connector_filters_sync_config(
            self.connector_id, filters={"sync": {"values": values}, "indexing": indexing or MANUAL_INDEXING}))
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def undo(self) -> None:
        """Put back every simulator change made since the last undo, newest first."""
        steps, self._undo = self._undo, []
        for step in reversed(steps):
            try:
                step()
            except Exception:  # noqa: BLE001 - every undo is attempted
                logger.exception("Undo of a simulator change failed")

    def remove(self) -> None:
        self.undo()
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if not self.connector_id or os.getenv("JIRA_SIM_KEEP_CONNECTOR") == "1":
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                action()
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    def on_teardown(self, undo: Callable[[], Any]) -> None:
        self._undo.append(undo)

    def _connector(self) -> dict[str, Any]:
        return _patient(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any]) -> Optional[str]:
        """Trigger a run and wait for the product to record its end; the outcome it recorded."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        started = time.monotonic()
        _patient(trigger)
        deadline = started + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended in %.0fs: %s", self.connector_id, time.monotonic() - started,
                            doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, *, full: bool = False) -> Optional[str]:
        outcome = await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))
        assert str(outcome).lower() == "succeeded", f"sync of {self.connector_id} ended {outcome!r}"
        return outcome

    async def records(self) -> list[dict[str, Any]]:
        """Live records of the connector, placeholders (parents outside the scope) left out."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, ext: r.externalRecordId, "
                "type: r.recordType, name: r.recordName, parent: r.externalParentId, deleted: r.isDeleted, "
                "placeholder: r.isPlaceholder, indexing: r.indexingStatus}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS ext, r.recordType AS "
                "type, r.recordName AS name, r.externalParentId AS parent, r.isDeleted AS deleted, r.isPlaceholder "
                "AS placeholder, r.indexingStatus AS indexing", params)
        return [r for r in rows or [] if not r.get("deleted") and not r.get("placeholder")]

    # ---- the source ----------------------------------------------------------------------------------

    def create_issue(self, project: str, summary: str, text: str = "") -> dict[str, Any]:
        made = self.sim.jira("POST", "/rest/api/3/issue", json={"fields": {
            "project": {"key": project}, "summary": summary, "issuetype": {"name": "Task"},
            "description": adf(text or summary)}})
        self.on_teardown(lambda: self.sim.jira("DELETE", f"/rest/api/3/issue/{made['id']}", ok=(204, 404)))
        return made

    def attach(self, issue_key: str, name: str, content: bytes) -> str:
        body = self.sim.jira("POST", f"/rest/api/3/issue/{issue_key}/attachments",
                             files={"file": (name, content, "text/plain")}, headers={"X-Atlassian-Token": "no-check"},
                             ok=(200,))
        return str(body[0]["id"])

    def move(self, issue_key: str, target: str) -> str:
        """Bulk move to another project; the issue's new key."""
        project = self.sim.jira("GET", f"/rest/api/3/project/{target}", params={"expand": "issueTypes"})
        type_id = next(t["id"] for t in project["issueTypes"] if t.get("name") == "Task")
        task = self.sim.jira("POST", "/rest/api/3/bulk/issues/move", json={
            "sendBulkNotification": False,
            "targetToSourcesMapping": {f"{target},{type_id}": {
                "issueIdsOrKeys": [issue_key], "inferClassificationDefaults": True, "inferFieldDefaults": True,
                "inferStatusDefaults": True, "inferSubtaskTypeDefault": True}}})
        for _ in range(60):
            progress = self.sim.jira("GET", f"/rest/api/3/bulk/queue/{task['taskId']}")
            if progress.get("status") in ("COMPLETE", "FAILED", "CANCELLED"):
                break
            time.sleep(1)
        assert progress.get("status") == "COMPLETE", f"bulk move of {issue_key}: {progress}"
        return self.sim.jira("GET", f"/rest/api/3/issue/{issue_key}", params={"fields": "project"})["key"]

    def browse_holders(self, project: str) -> list[dict[str, Any]]:
        scheme = self.sim.jira("GET", f"/rest/api/3/project/{project}/permissionscheme")
        full = self.sim.jira("GET", f"/rest/api/3/permissionscheme/{scheme['id']}", params={"expand": "all"})
        return [g["holder"] for g in full.get("permissions") or [] if g.get("permission") == "BROWSE_PROJECTS"]

    def account_of(self, email: str) -> str:
        return next(p["account_id"] for p in self.sim.people() if p["email"].lower() == email.lower())

    def outsider_of(self, project: str) -> Viewer:
        """A probed, active, licensed member who sees no issue of ``project`` now."""
        issues = {i for i, t in World.read(self.sim).issues.items() if t["project"] == project}
        for v in self.people:
            if v.category in ("member", "u_lead", "u_sec", "u_reporter") and v.email == v.expect_as:
                a = self.sim.access(v.email)
                if a.get("licensed") and a.get("active") and not issues & {str(i) for i in a["jira_ids"]}:
                    return v
        pytest.skip(f"every probed member already sees {project}")

    def visible_to(self, email: str) -> set[str]:
        return {str(i) for i in self.sim.access(email)["jira_ids"]}

    # ---- the comparison --------------------------------------------------------------------------------

    def _expected(self, world: World) -> dict[str, set[str]]:
        """Per probed person, the issue ids in the sync's scope Jira shows them that the connector can read."""
        scope = {iid for iid, t in world.issues.items() if t["project"] in self.scope_keys and self.in_scope(t)}
        views: dict[str, set[str]] = {}
        for email in {v.expect_as for v in self.people}:
            a = self.sim.access(email)
            views[email] = ({str(i) for i in a.get("jira_ids") or []}
                            - {str(i) for i in a.get("not_syncable_ids") or []}) & scope
        return views

    def _listed(self, viewer: Viewer) -> set[str]:
        ids: set[str] = set()
        params: dict[str, Any] = {"flattened": "true", "origins": "CONNECTOR", "connectorIds": self.connector_id,
                                  "limit": 200}
        for _ in range(1000):
            resp = _patient(lambda: viewer.get("/api/v1/knowledgeBase/knowledge-hub/nodes", params=params))
            if resp.status_code in NO_ACCESS_STATUSES:
                return ids
            assert resp.status_code == 200, f"knowledge hub as {viewer.email}: HTTP {resp.status_code} {resp.text[:200]}"
            body = resp.json()
            ids |= {str(i["id"]) for i in body.get("items") or [] if i.get("recordType")}
            cursor = (body.get("pagination") or {}).get("nextCursor")
            if not cursor:
                return ids
            params = {"cursor": cursor}
        raise AssertionError(f"the knowledge hub listing of {viewer.email} did not end")

    async def differences(self) -> list[dict[str, Any]]:
        world = World.read(self.sim)
        expected = self._expected(world)
        records = await self.records()
        sa_view = expected[self.sim.email]
        problems: list[dict[str, Any]] = []

        issue_of: dict[str, Optional[str]] = {}  # record id -> issue id it belongs to (None: not in the source)
        by_ext: dict[str, list[str]] = defaultdict(list)
        for r in records:
            ext = str(r["ext"])
            by_ext[ext].append(r["id"])
            if r["type"] == "TICKET":
                issue_of[r["id"]] = ext if ext in world.issues else None
            elif ext.startswith("attachment_"):
                issue_of[r["id"]] = world.file_issue.get(ext.removeprefix("attachment_"))
            elif ext.startswith("comment_"):
                issue_of[r["id"]] = world.comment_issue.get(ext.removeprefix("comment_"))
            else:
                issue_of[r["id"]] = None
        problems += [{"type": "DUPLICATE", "id": ext} for ext, ids in by_ext.items() if len(ids) > 1]
        tickets = {str(r["ext"]) for r in records if r["type"] == "TICKET"}
        problems += [{"type": "MISSING", "issue": world.issues[i]["key"]} for i in sorted(sa_view - tickets)]
        file_records = {str(r["ext"]).removeprefix("attachment_"): r["id"] for r in records if r["type"] == "FILE"}
        by_id = {r["id"]: r for r in records}

        gate = asyncio.Semaphore(LIST_CONCURRENCY)

        async def listing(viewer: Viewer) -> set[str]:
            async with gate:
                return await asyncio.to_thread(self._listed, viewer)

        listed = await asyncio.gather(*(listing(v) for v in self.people))
        for viewer, seen in zip(self.people, listed):
            want = expected[viewer.expect_as]
            unknown = seen - set(by_id)  # listed, but not a live record of this connector
            problems += [{"type": "STALE", "user": viewer.email, "record": rid} for rid in sorted(unknown)[:5]]
            for rid in seen & set(by_id):
                issue, r = issue_of[rid], by_id[rid]
                t = world.issues.get(issue) if issue else None
                if t is None or t["project"] not in self.scope_keys or not self.in_scope(t):
                    problems.append({"type": "STALE", "user": viewer.email, "record": r["name"], "kind": r["type"]})
                elif issue not in want:
                    problems.append({"type": "LEAK", "user": viewer.email, "record": r["name"], "kind": r["type"],
                                     "issue": t["key"]})
            seen_tickets = {str(by_id[rid]["ext"]) for rid in seen & set(by_id) if by_id[rid]["type"] == "TICKET"}
            problems += [{"type": "DENIED", "user": viewer.email, "issue": world.issues[i]["key"], "kind": "TICKET"}
                         for i in sorted((want & tickets) - seen_tickets)]
            for i in sorted(want & tickets):
                for f in world.issues[i].get("files") or []:
                    rid = file_records.get(str(f["id"]))
                    if rid and rid not in seen:
                        problems.append({"type": "DENIED", "user": viewer.email, "issue": world.issues[i]["key"],
                                         "kind": "FILE", "record": f["name"]})
            problems += await self._open_probe(viewer, seen & set(by_id), set(by_id) - seen)
        return problems

    async def _open_probe(self, viewer: Viewer, listed: set[str], unlisted: set[str]) -> list[dict[str, Any]]:
        """Opening agrees with listing, for a few records each way."""
        out: list[dict[str, Any]] = []
        for rid, should in [(r, True) for r in sorted(listed)[:OPENS_PER_PERSON]] + \
                           [(r, False) for r in sorted(unlisted)[:OPENS_PER_PERSON]]:
            status = await asyncio.to_thread(
                lambda: _patient(lambda: viewer.get(f"/api/v1/knowledgeBase/record/{rid}")).status_code)
            if status != 200 and status not in NO_ACCESS_STATUSES:
                out.append({"type": "UNSETTLED", "user": viewer.email, "record": rid, "status": status})
            elif (status == 200) != should:
                out.append({"type": "OPEN", "user": viewer.email, "record": rid, "listed": should, "status": status})
        return out

    async def assert_matches_source(self, label: str,
                                    known: Optional[Callable[[dict[str, Any]], bool]] = None) -> dict[str, int]:
        """Every probed person lists exactly the issues Jira shows them (in the scope, readable by the connector),
        with their attachments; nothing missing, stale or stored twice. Returns per-person expected counts.

        ``known`` picks out the differences a known PipesHub bug causes: they do not fail this check, and are kept
        in ``self.known_seen`` for the test to turn into an xfail (or a failure once the bug is fixed)."""
        known = known or (lambda problem: False)
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences()
            unknown = [p for p in problems if not known(p)]
            if not unknown or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        self.known_seen = [p for p in problems if known(p)]
        assert not unknown, (
            f"{label}: PipesHub differs from Jira in {len(unknown)} way(s) "
            f"({dict(Counter(p['type'] for p in unknown))}): {unknown[:25]}")
        expected = self._expected(World.read(self.sim))
        counts = {v.email: len(expected[v.expect_as]) for v in self.people}
        logger.info("%s: parity for %d people: %s (known bug: %d)", label, len(counts), counts, len(self.known_seen))
        return counts


def connector_base_url() -> str:
    return (os.getenv("JIRA_CONNECTOR_BASE_URL") or os.getenv("JIRA_TEST_BASE_URL") or "").rstrip("/")


# ---- fixtures ------------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def jira_sim() -> JiraSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    email, token = os.getenv("JIRA_TEST_EMAIL", ""), os.getenv("JIRA_TEST_API_TOKEN", "")
    if not url or not email or not token:
        source_unavailable("The Jira simulator this suite syncs from is not configured.",
                           secrets=[SIM_URL_ENV, "JIRA_TEST_EMAIL", "JIRA_TEST_API_TOKEN"])
    sim = JiraSim(url, email, token)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    if "ticket_index" not in sim.call("GET", "/_sim/jira/expected", items="false", ids="true"):
        pytest.skip("the simulator at this commit has no issue index (/_sim/jira/expected?ids=true): "
                    "the jira_sim suite needs a newer CONNSIM_REF")
    return sim


def pick_people(sim: JiraSim, n: int = PEOPLE) -> dict[str, str]:
    """``email -> category``: one person per access path the oracle names, inactive and unlicensed people, and the
    licensed people with the most and fewest visible issues, up to ``n``; example domains only."""
    everyone = [p for p in sim.people() if is_example(p["email"]) and p["email"].lower() != sim.email]
    chosen: dict[str, str] = {}
    for category, p in (sim.call("GET", "/_sim/jira/profiles") or {}).items():
        if p and is_example(p["email"]) and p["email"].lower() != sim.email:
            chosen.setdefault(p["email"].lower(), category)
    for p in [p for p in everyone if not p["active"]][:2]:
        chosen.setdefault(p["email"].lower(), "inactive")
    counted = []
    for p in everyone:
        if p["email"].lower() in chosen or not p["active"]:
            continue
        a = sim.call("GET", "/_sim/jira/access", email=p["email"])
        counted.append((a["jira_visible"], p["email"].lower(), bool(a.get("licensed"))))
    for _, email, _ in [c for c in counted if not c[2]][:2]:
        chosen.setdefault(email, "unlicensed")
    licensed = sorted(c for c in counted if c[2])
    while len(chosen) < n and licensed:
        _, email, _ = licensed.pop(-1 if len(licensed) % 2 else 0)  # alternately the most and the fewest
        chosen.setdefault(email, "member")
    return chosen


class _RateLimited(Exception):
    pass


def _login(client: PipeshubClient, email: str, password: str) -> Optional[str]:
    try:
        return local_auth.log_in(client.base_url, email, password, client.timeout_seconds)
    except (requests.HTTPError, RuntimeError) as exc:
        if "429" in str(exc):
            raise _RateLimited(str(exc)) from exc
        return None


def _has_credentials(email: str) -> bool:
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        return client[MONGO_DB_NAME].userCredentials.count_documents({"email": email}) > 0
    finally:
        client.close()


def _account(client: PipeshubClient, email: str, name: str) -> Optional[SecondUser]:
    """A logged-in account with this e-mail: one that already signs in with the suite's password (or
    ``JIRA_SIM_PEOPLE_PASSWORD``), else a new one. None when it has a password this suite does not know, which it
    never overwrites: on a shared stack someone else signs in with it. Retried while logins answer 429."""
    for attempt in range(6):
        try:
            for password in filter(None, (TEST_USER_PASSWORD, os.getenv("JIRA_SIM_PEOPLE_PASSWORD"))):
                token = _login(client, email, password)
                if token:
                    graph_user = _wait_for_graph_user(client, email)
                    return SecondUser(user_id=str(graph_user.get("userId") or ""),
                                      graph_id=str(graph_user.get("id") or ""), email=email, token=token,
                                      base_url=client.base_url, timeout=client.timeout_seconds)
            if _has_credentials(email):
                logger.warning("%s already has a password this suite does not know; not probed", email)
                return None
            return source_user_account(client, email, name)
        except _RateLimited:
            if attempt == 5:
                raise
            time.sleep(30 * (attempt + 1))
    raise AssertionError("unreachable")


@pytest.fixture(scope="session")
def jira_sim_people(jira_sim: JiraSim, pipeshub_client: PipeshubClient) -> list[Viewer]:
    """The probed people: simulated Jira users with PipesHub accounts (kept after the session, as the other
    simulator suites do: a deleted e-mail cannot join the org again), the connector's own account, a PipesHub user
    who is not on the site, and the creator (the admin), who reaches what the connector's account reaches."""
    pipeshub_client._ensure_access_token()
    assert is_example(jira_sim.email), f"{jira_sim.email} is not an example-domain address; the suite creates accounts for it"
    domain = jira_sim.email.rsplit("@", 1)[-1]
    outsider = f"it-jira-sim-outsider@{domain}"
    assert jira_sim.call("GET", "/_sim/jira/access", email=outsider).get("outsider"), f"{outsider} is on the site"
    # More candidates than needed: a person whose account has someone else's password is passed over.
    chosen = {jira_sim.email: "sync-account", outsider: "not-on-site", **pick_people(jira_sim, PEOPLE + 10)}
    people: list[Viewer] = []
    for email, category in chosen.items():
        if len(people) >= PEOPLE + 2:
            break
        user = _account(pipeshub_client, email, f"Jira sim {email.split('@')[0]}")
        if user is None:
            continue
        people.append(Viewer(email=email, expect_as=email, category=category,
                             get=lambda path, params=None, u=user: requests.get(
                                 f"{u.base_url}{path}", headers=u.headers, params=params, timeout=u.timeout)))
    people.append(Viewer(email="creator (admin)", expect_as=jira_sim.email, category="creator",
                         get=lambda path, params=None: pipeshub_client.request("GET", path, params=params)))
    logger.info("Probed people: %s", {v.email: v.category for v in people})
    return people


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def jira_sim_world(jira_sim: JiraSim, jira_sim_people: list[Viewer], pipeshub_client: PipeshubClient,
                         graph_provider: Any):
    world = JiraSimWorld(jira_sim, pipeshub_client, graph_provider, jira_sim_people)
    try:
        yield world
    finally:
        world.remove()
