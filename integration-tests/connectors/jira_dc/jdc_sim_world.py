# pyright: ignore-file

"""Jira Data Center against the connectors-simulator: who may browse which issue, as Data Center decides it.

The simulator (``connsim serve jiradc``) serves the REST API the Jira Data Center connector calls (``/rest/api/2``:
projects, permission schemes, project roles, groups (nested), application roles, issue security schemes and levels,
issues, comments, attachments, users; ``/rest/auditing``: deletions) and an oracle: ``/_sim/jiradc/expected?ids=true``
lists every issue a complete sync holds (the connector's account's view, archived issues left out) with its
attachments, and ``/_sim/jiradc/access?email=..&ids=true`` the issue ids Jira lets that person browse (``jira_ids``:
permission schemes with every holder kind, project roles, groups and nested groups, application roles, "anyone",
issue security levels, deactivated and unlicensed accounts). Jira's rule, not the connector's: the comparison then
says whether PipesHub serves each person exactly that.

Every probed person is a PipesHub account with the Jira user's e-mail, logged in, and lists the connector's records
in the Knowledge Hub; a few listed and unlisted records are also opened (``GET /api/v1/knowledgeBase/record/:id``),
so a listing that disagrees with the access check fails too. The creator of the connector reaches what the
connector's account reaches. Issues and attachments are compared kind by kind (the Knowledge Hub lists both; a
comment is part of its issue's content, not a record). The differences:

  LEAK         a person lists an issue (or an attachment of one) Jira does not let them browse
  DENIED       Jira lets a person browse an issue in the sync's scope, PipesHub does not list it (or its attachment)
  MISSING      an issue or attachment in the sync's scope has no live record
  STALE        a record of an issue that is gone, or outside the sync's scope, is still live or listed
  DUPLICATE    two live records for one issue or attachment
  OPEN         opening a record disagrees with the listing (listed but refused, or unlisted but opened)
  UNSETTLED    opening a record answered neither 200 nor a refusal (a 5xx, an expired login)

Only reserved example domains (``*.example.com`` and the like) get new accounts: a simulated site can hold real
people, and nothing here may reach them. Other people are probed only when they already sign in with a password the
run is given (``JIRA_DC_SIM_EXTRA_PEOPLE``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import local_auth
import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from config import MONGO_DB_NAME, MONGO_URI, TEST_USER_PASSWORD
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    _wait_for_graph_user,
    source_user_account,
)
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]
from pymongo import MongoClient

logger = logging.getLogger("jira-dc-sim")

CONNECTOR_TYPE = "Jira Data Center"
SIM_URL_ENV = "JIRA_DC_SIM_URL"
CONNECTOR_URL = os.getenv("JIRA_DC_SIM_CONNECTOR_URL", "http://jiradc-sim").rstrip("/")
# The simulator keeps no secrets: a personal access token is ``pat-<username>``.
SYNC_ACCOUNT = "svc-pipeshub-sync"
SYNC_TOKEN = os.getenv("JIRA_DC_SIM_TOKEN", f"pat-{SYNC_ACCOUNT}")
SYNC_TIMEOUT_SEC = int(os.getenv("JIRA_DC_SIM_SYNC_TIMEOUT_SEC", "1200"))
SETTLE_TIMEOUT_SEC = int(os.getenv("JIRA_DC_SIM_SETTLE_TIMEOUT_SEC", "120"))
SYNC_POLL_SEC = 5
SETTLE_POLL_SEC = 10
# Simulated people probed besides the connector's account, the outsider and the creator.
PEOPLE = int(os.getenv("JIRA_DC_SIM_PEOPLE", "16"))
OPENS_PER_PERSON = 3
LIST_CONCURRENCY = 4
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example")
MANUAL_INDEXING = {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}
FILE_PREFIX = "attachment_"
# The suite's simulator switches (``/_sim/jiradc/switches``): the issue security level members readable, so the
# connector applies each level (``_load_issue_security``; without them it closes every leveled issue, the known gap
# TC-JDCSIM-ACC-002 holds), and a ``user`` Browse holder named by its user key, as the connector reads it (named by
# username, the simulator's default, it grants that user nothing: TC-JDCSIM-ACC-009).
BASE_SWITCHES: dict[str, Any] = {"level_members": True, "holder_user_parameter": "key"}


def is_example(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_DOMAINS)


def list_filter(operator: str, values: Iterable[str]) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": sorted(values)}


def date_filter(after: int | None = None, before: int | None = None) -> dict[str, Any]:
    return {"type": "datetime", "operator": "is_before" if after is None else "is_after",
            "value": {"start": after, "end": before}}


def _patient(call: Callable[[], Any]) -> Any:
    """``call()``, again while the shared stack answers 429 (its API rate limit), 500, 502 or 503, or does not answer
    in time: a busy shared stack does all of these for minutes at a time.
    shortcut: a create retried after a 500 may leave a second connector; the suite's names make it findable."""
    for attempt in range(8):
        try:
            result = call()
        except PipeshubClientError as exc:
            if not any(code in str(exc) for code in ("429", "500", "502", "503")) or attempt == 7:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 7:
                raise
            time.sleep(10 * (attempt + 1))
            continue
        if not isinstance(result, requests.Response) or result.status_code not in (429, 500, 502, 503) or attempt == 7:
            return result
        retry = 5.0
        if result.status_code == 429:
            try:
                retry = float((result.json().get("error") or {}).get("retryAfter") or 5)
            except ValueError:
                pass
        time.sleep(retry + attempt)
    raise AssertionError("unreachable")


class JiraDcSim:
    """The simulator: its control API (``/_sim/...``, never faulted) and Jira's REST API as the sync account."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = requests.Session()
        self.svc_email = ""

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None, timeout=120)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def jira(self, method: str, path: str, *, ok: Iterable[int] = (200, 201, 204), **kwargs: Any) -> Any:
        """Jira's own REST API, as the connector's account."""
        headers = kwargs.setdefault("headers", {})
        headers.setdefault("Accept", "application/json")
        headers["Authorization"] = f"Bearer {SYNC_TOKEN}"
        resp = self.http.request(method, f"{self.base_url}{path}", timeout=120, **kwargs)
        assert resp.status_code in tuple(ok), f"Jira {method} {path}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else None

    def reset(self) -> None:
        """The world as built, with the suite's switches and no fault of an earlier test."""
        self.call("DELETE", "/_sim/faults")
        self.call("POST", "/_sim/reset")
        self.call("DELETE", "/_sim/jiradc/switches")
        self.switches(**BASE_SWITCHES)

    def switches(self, **values: Any) -> dict[str, Any]:
        return self.call("POST", "/_sim/jiradc/switches", values)

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/jiradc/expected", ids="true")

    def access(self, email: str) -> dict[str, Any]:
        return self.call("GET", "/_sim/jiradc/access", email=email, ids="true")

    def users(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/jiradc/users")

    def mutate(self, *ops: dict[str, Any]) -> list[dict[str, Any]]:
        return self.call("POST", "/_sim/jiradc/mutate", list(ops))

    def advance(self, **counts: int) -> dict[str, Any]:
        """Seeded changes the simulator's engine picks the targets of (``move``, ``delete``, ...): what it changed."""
        return self.call("POST", "/_sim/jiradc/clock/advance", {"counts": counts})["changes"]

    def projects(self) -> list[dict[str, Any]]:
        return self.jira("GET", "/rest/api/2/project")

    def browse_holders(self, project: str) -> list[dict[str, Any]]:
        scheme = self.jira("GET", f"/rest/api/2/project/{project}/permissionscheme")
        rows = self.jira("GET", f"/rest/api/2/permissionscheme/{scheme['id']}/permission")
        rows = rows.get("permissions", rows) if isinstance(rows, dict) else rows
        return [r["holder"] for r in rows if r.get("permission") in ("BROWSE_PROJECTS", "BROWSE")]

    def group_members(self, group: str) -> list[str]:
        """Usernames of a group's active members (nested groups' members included, as Data Center lists them)."""
        out, start = [], 0
        while True:
            page = self.jira("GET", "/rest/api/2/group/member", params={"groupname": group, "startAt": start,
                                                                         "maxResults": 50})
            out += [u["name"] for u in page.get("values") or []]
            if page.get("isLast", True) or not page.get("values"):
                return out
            start += len(page["values"])


@dataclass
class World:
    """One snapshot of the source: every issue a complete sync holds, with its attachments."""

    issues: dict[str, dict[str, Any]]  # issue id -> ticket_index entry (key, project, created_ms, updated_ms, level, files)
    file_issue: dict[str, str] = field(default_factory=dict)  # "attachment_<id>" -> issue id

    @classmethod
    def read(cls, sim: JiraDcSim) -> World:
        index = sim.expected()["ticket_index"]
        world = cls(issues=index)
        for iid, t in index.items():
            t["project"] = t["key"].rsplit("-", 1)[0]
            for f in t.get("files") or []:
                world.file_issue[f"{FILE_PREFIX}{f}"] = iid
        return world

    def by_key(self, key: str) -> str:
        return next(i for i, t in self.issues.items() if t["key"] == key)

    def project_issues(self, project: str) -> list[str]:
        return sorted((i for i, t in self.issues.items() if t["project"] == project), key=int)


@dataclass
class Viewer:
    """Someone who lists and opens records: a probed account, or the connector's creator (the admin client)."""

    email: str
    get: Callable[..., requests.Response]
    expect_as: str  # whose Jira view this person should get (the creator gets the connector account's)
    category: str = ""


Scope = Callable[[dict[str, Any]], bool]  # ticket_index entry -> in the sync's scope


def everything(issue: dict[str, Any]) -> bool:
    return True


class JiraDcSimWorld:
    """One connector over the simulator, and the comparison of what PipesHub serves with what Jira shows."""

    def __init__(self, sim: JiraDcSim, client: PipeshubClient, graph: Any, people: list[Viewer]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.people = people
        self.connector_id: str | None = None
        self.scope: Scope = everything
        self.base_url = CONNECTOR_URL
        self.known_seen: list[dict[str, Any]] = []
        self._fault_rules: list[dict[str, Any]] = []

    # ---- the connector -------------------------------------------------------------------------------

    def _config(self, filters: dict[str, Any] | None, indexing: dict[str, Any] | None) -> dict[str, Any]:
        return {"auth": {"authType": "API_TOKEN", "baseUrl": self.base_url, "apiToken": SYNC_TOKEN},
                "filters": {"sync": {"values": filters or {}}, "indexing": indexing or MANUAL_INDEXING}}

    async def start(self, *, filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None,
                    scope: Scope = everything, base_url: str | None = None) -> str | None:
        self.scope = scope
        self.base_url = (base_url or CONNECTOR_URL).rstrip("/")
        instance = _patient(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"jira-dc-sim-{uuid.uuid4().hex[:8]}", scope="team",
            config=self._config(filters, indexing), auth_type="API_TOKEN"))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def set_filters(self, *, filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None,
                          scope: Scope = everything) -> str | None:
        """New filters (the connector must be off to take them), then the sync that turning it on starts."""
        self.scope = scope
        await self._wait_idle()
        _patient(lambda: self.client.toggle_sync(self.connector_id, enable=False))
        cfg = self._config(filters, indexing)["filters"]
        _patient(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=cfg))
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove(self) -> None:
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if not self.connector_id or os.getenv("JIRA_DC_SIM_KEEP_CONNECTOR") == "1":
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                _patient(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)
        self.connector_id = None

    def _connector(self) -> dict[str, Any]:
        return _patient(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any]) -> str | None:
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

    async def sync(self, *, full: bool = False) -> str | None:
        outcome = await self._run(lambda: self.client.resync_connector(
            self.connector_id, full_sync=full, connector_name=CONNECTOR_TYPE))
        assert str(outcome).lower() == "succeeded", f"sync of {self.connector_id} ended {outcome!r}"
        return outcome

    async def records(self, *, placeholders: bool = False) -> list[dict[str, Any]]:
        """Live records of the connector: not deleted and still filed under a record group (a full sync unlinks what
        it no longer sees: every edge goes, the node stays, and the record is gone for every reader). Placeholders
        (parents outside the scope) only when asked for."""
        rows = await self.graph.fetch_records_by_type(self.connector_id, "", scoped=True)
        return [{"id": r.get("id") or r.get("_key"), "ext": r.get("externalRecordId"), "type": r.get("recordType"),
                 "name": r.get("recordName"), "indexing": r.get("indexingStatus"),
                 "revision": r.get("externalRevisionId"), "parent": r.get("externalParentId")}
                for r in rows or [] if not r.get("isDeleted") and bool(r.get("isPlaceholder")) == placeholders]

    async def record_of(self, external_id: str) -> dict[str, Any] | None:
        return next((r for r in await self.records() if str(r["ext"]) == str(external_id)), None)

    # ---- the source ----------------------------------------------------------------------------------

    def create_issue(self, project: str, summary: str, text: str = "", issue_type: str = "Task") -> dict[str, Any]:
        """A new issue as the connector's account: ``{"id", "key"}``."""
        return self.sim.jira("POST", "/rest/api/2/issue", json={"fields": {
            "project": {"key": project}, "summary": summary, "issuetype": {"name": issue_type},
            "description": text or summary}})

    def edit_issue(self, key: str, **fields: Any) -> None:
        self.sim.jira("PUT", f"/rest/api/2/issue/{key}", json={"fields": fields})

    def comment(self, key: str, text: str, visibility: dict[str, str] | None = None) -> str:
        body: dict[str, Any] = {"body": text}
        if visibility:
            body["visibility"] = visibility
        return str(self.sim.jira("POST", f"/rest/api/2/issue/{key}/comment", json=body)["id"])

    def attach(self, key: str, name: str, content: bytes) -> str:
        made = self.sim.jira("POST", f"/rest/api/2/issue/{key}/attachments",
                             files={"file": (name, content, "text/plain")}, headers={"X-Atlassian-Token": "no-check"})
        return str(made[0]["id"])

    def delete_issue(self, key: str) -> None:
        self.sim.jira("DELETE", f"/rest/api/2/issue/{key}", ok=(204,))

    def faults(self, *rules: dict[str, Any]) -> None:
        self.sim.call("DELETE", "/_sim/faults")
        self.sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})
        self._fault_rules = list(rules)

    def clear_faults(self) -> int:
        """Remove the faults; how many fired. A test whose fault the connector never reached proves nothing."""
        fired = self.sim.call("GET", "/_sim/faults/log") or []
        rules, self._fault_rules = self._fault_rules, []
        self.sim.call("DELETE", "/_sim/faults")
        assert not rules or fired, f"no injected fault fired, so the test proves nothing: {rules}"
        return len(fired)

    def viewer(self, category: str) -> Viewer | None:
        return next((v for v in self.people if v.category == category), None)

    def view(self, email: str, world: World | None = None) -> set[str]:
        """The issue ids in the sync's scope Jira lets this person browse."""
        world = world or World.read(self.sim)
        scoped = {i for i, t in world.issues.items() if self.scope(t)}
        return {str(i) for i in self.sim.access(email).get("jira_ids") or []} & scoped

    # ---- the comparison --------------------------------------------------------------------------------

    def _listed(self, viewer: Viewer) -> set[str]:
        ids: set[str] = set()
        params: dict[str, Any] = {"flattened": "true", "origins": "CONNECTOR", "connectorIds": self.connector_id,
                                  "limit": 200}
        for _ in range(2000):
            resp = _patient(lambda q=params: viewer.get("/api/v1/knowledgeBase/knowledge-hub/nodes", params=q))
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

    async def differences(self, world: World | None = None) -> tuple[list[dict[str, Any]], dict[str, Counter]]:
        """The differences, and per probed person the number of issues and attachments they should list."""
        world = world or World.read(self.sim)
        scoped = {i: t for i, t in world.issues.items() if self.scope(t)}
        wanted: dict[str, tuple[str, str]] = {}  # external id -> (kind, issue id)
        for i, t in scoped.items():
            wanted[i] = ("issue", i)
            wanted |= {f"{FILE_PREFIX}{f}": ("attachment", i) for f in t.get("files") or []}
        records = await self.records()
        placeholders = {r["id"] for r in await self.records(placeholders=True)}
        problems: list[dict[str, Any]] = []

        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[str(r["ext"])].append(r)
        problems += [{"type": "DUPLICATE", "id": ext, "kind": rs[0]["type"]} for ext, rs in by_ext.items() if len(rs) > 1]
        problems += [{"type": "MISSING", "kind": kind, "issue": scoped[i]["key"], "id": ext}
                     for ext, (kind, i) in sorted(wanted.items()) if ext not in by_ext]
        problems += [{"type": "STALE", "kind": r["type"], "record": r["name"], "id": r["ext"]}
                     for r in records if str(r["ext"]) not in wanted]
        item_of = {r["id"]: wanted.get(str(r["ext"])) for r in records}
        record_of = {str(r["ext"]): r["id"] for r in records}

        gate = asyncio.Semaphore(LIST_CONCURRENCY)

        async def listing(viewer: Viewer) -> set[str]:
            async with gate:
                return await asyncio.to_thread(self._listed, viewer)

        listed = await asyncio.gather(*(listing(v) for v in self.people))
        views = {e: {str(i) for i in self.sim.access(e).get("jira_ids") or []} for e in {v.expect_as for v in self.people}}
        live = set(item_of)
        counts: dict[str, Counter] = {}
        for viewer, seen in zip(self.people, listed):
            seen = seen - placeholders
            view = views[viewer.expect_as]
            want = {ext for ext, (_, i) in wanted.items() if i in view}
            counts[viewer.email] = Counter(wanted[ext][0] for ext in want)
            problems += [{"type": "STALE", "user": viewer.email, "record": rid}
                         for rid in sorted(seen - live)[:5]]  # listed, but not a live record of this connector
            for rid in seen & live:
                it = item_of[rid]
                if it is not None and it[1] not in view:
                    problems.append({"type": "LEAK", "user": viewer.email, "kind": it[0], "issue": scoped[it[1]]["key"],
                                     "id": it[1]})
            for ext in sorted(want):
                rid = record_of.get(ext)
                if rid and rid not in seen:
                    kind, i = wanted[ext]
                    problems.append({"type": "DENIED", "user": viewer.email, "kind": kind, "issue": scoped[i]["key"],
                                     "id": i})
            problems += await self._open_probe(viewer, seen & live, live - seen)
        facts = self._facts(world)
        facts["parent_outside"] = {i for i, t in scoped.items() if t.get("parent_id") and str(t["parent_id"]) not in scoped}
        facts["expect_as"] = {v.email: v.expect_as for v in self.people}
        for p in problems:
            bug = _known_bug(p, facts)
            if bug:
                p["bug"] = bug
        return problems, counts

    def _facts(self, world: World) -> dict[str, Any]:
        """What the known-bug rules need."""
        switches = self.sim.call("GET", "/_sim/jiradc/switches")
        holders = self.sim.expected().get("browse_user_holders") or {}
        return {"leveled": {i for i, t in world.issues.items() if t.get("level") is not None},
                "levels_readable": bool(switches.get("level_members")),
                "holders_by_name": switches.get("holder_user_parameter") == "name",
                "user_holders": {i: {e.lower() for e in holders.get(str(t["project_id"])) or []}
                                 for i, t in world.issues.items()}}

    async def _open_probe(self, viewer: Viewer, listed: set[str], unlisted: set[str]) -> list[dict[str, Any]]:
        """Opening agrees with listing, for a few records each way."""
        out: list[dict[str, Any]] = []
        for rid, should in [(r, True) for r in sorted(listed)[:OPENS_PER_PERSON]] + \
                           [(r, False) for r in sorted(unlisted)[:OPENS_PER_PERSON]]:
            status = await asyncio.to_thread(
                lambda r=rid: _patient(lambda: viewer.get(f"/api/v1/knowledgeBase/record/{r}")).status_code)
            if status != 200 and status not in NO_ACCESS_STATUSES:
                out.append({"type": "UNSETTLED", "user": viewer.email, "record": rid, "status": status})
            elif (status == 200) != should:
                out.append({"type": "OPEN", "user": viewer.email, "record": rid, "listed": should, "status": status})
        return out

    async def assert_matches_source(self, label: str,
                                    known: Callable[[dict[str, Any]], str | None] | None = None) -> dict[str, Counter]:
        """Every probed person lists exactly the issues and attachments Jira lets them browse, within the sync's
        scope; nothing missing, stale or stored twice. Returns per person the expected count of each kind.

        ``known`` names (a ``KNOWN_BUGS`` key) the differences a known PipesHub bug causes, beyond the default rules:
        they do not fail this check, and are kept in ``self.known_seen`` for the test to turn into an xfail (or a
        failure once the bug is fixed, see ``raise_known``)."""
        extra = known or (lambda problem: None)

        def is_known(problem: dict[str, Any]) -> bool:
            problem.setdefault("bug", extra(problem))
            if not problem["bug"]:
                del problem["bug"]
            return "bug" in problem

        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems, counts = await self.differences()
            unknown = [p for p in problems if not is_known(p)]
            if not unknown or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        self.known_seen += [p for p in problems if is_known(p)]
        if unknown and os.getenv("JIRA_DC_SIM_DUMP_DIR"):  # every difference, for a person to read
            Path(os.environ["JIRA_DC_SIM_DUMP_DIR"], f"diff-{self.connector_id}-{int(time.time())}.json").write_text(
                json.dumps({"label": label, "people": {v.email: v.category for v in self.people}, "problems": problems}))
        assert not unknown, (
            f"{label}: PipesHub differs from Jira Data Center in {len(unknown)} way(s) "
            f"({dict(Counter((p['type'], p.get('kind', '')) for p in unknown))}): {unknown[:25]}")
        logger.info("%s: parity for %d people: %s (known bug: %d)", label, len(counts),
                    {e: dict(c) for e, c in counts.items()}, len(self.known_seen))
        return counts


# Known PipesHub gaps (JIRA_DC_SIM_ITS.md, "Known bugs"): the differences each one causes.
KNOWN_BUGS = {
    "leveled-issues-closed-without-level-members": (
        "Without a readable /rest/api/2/issuesecurityschemes/{id}/members (not in Data Center's documented REST API, "
        "and absent on the simulator by default) the connector closes every issue at a security level to everyone, "
        "though Jira lets the level's holders browse it (jira_data_center/connector.py _load_issue_security: "
        "`members_readable stays False: leveled issues are closed`)"),
    "user-holder-named-by-username": (
        "A permission scheme's `user` Browse holder whose `parameter` is the username (the simulator's default; its "
        "documentation says a live 10.3 answers so, which no recording confirms) grants that user nothing: the "
        "connector looks the parameter up only as a user key (jira_data_center/connector.py "
        "_fetch_project_permission_scheme, `listed = (user_by_key or {}).get(holder_param)`), so a person, the "
        "connector's own account among them, who browses a project only as a named user is denied all of it"),
    "parent-outside-date-filter": (
        "An issue a created or modified date filter keeps, whose parent (epic, or the issue of a sub-task) the filter "
        "leaves out, is synced but served to nobody, with its attachments: it inherits its access from the parent "
        "record, which the filtered sync never writes (the same bug the jira_sim suite holds for Jira Cloud; only a "
        "placeholder parent is noted as seen by a full sync, "
        "core/base/data_processor/data_source_entities_processor.py, `_note_full_sync_seen` for `is_placeholder`)"),
}


def _known_bug(p: dict[str, Any], facts: dict[str, Any]) -> str | None:
    if p["type"] != "DENIED":
        return None
    if p.get("id") in facts.get("parent_outside", ()):
        return "parent-outside-date-filter"
    if not facts["levels_readable"] and p.get("id") in facts["leveled"]:
        return "leveled-issues-closed-without-level-members"
    user = facts.get("expect_as", {}).get(p.get("user", ""), p.get("user", ""))
    if facts["holders_by_name"] and user in facts["user_holders"].get(p.get("id"), ()):
        return "user-holder-named-by-username"
    return None


class KnownBug(Exception):
    """Raised when only known bugs' differences were left: a strict xfail(raises=KnownBug) turns red once fixed."""


def raise_known(world: JiraDcSimWorld, only: str | None = None) -> None:
    """Raise KnownBug when the known bugs (or only the one named) caused differences."""
    seen = sorted({p["bug"] for p in world.known_seen if only in (None, p["bug"])})
    world.known_seen = []
    if seen:
        raise KnownBug("; ".join(f"{b}: {KNOWN_BUGS[b]}" for b in seen))


# ---- people ----------------------------------------------------------------------------------------------------


def pick_people(sim: JiraDcSim, n: int = PEOPLE) -> dict[str, str]:
    """``e-mail -> category``: deactivated and unlicensed accounts, the user named as a Browse holder, a project lead,
    a member of a project role or of a group holder, then one person per distinct view (who browses what), the
    people with the most and the fewest issues first, up to ``n``. Example domains only."""
    users = [u for u in sim.users() if u["email"] and is_example(u["email"]) and u["idx"] != 0]
    # A holder names a user by key or by username (switch holder_user_parameter); a role actor by username.
    by_name = {ref: u["email"].lower() for u in users for ref in (u["username"], u["key"])}
    access = {u["email"].lower(): sim.call("GET", "/_sim/jiradc/access", email=u["email"], ids="true") for u in users}
    chosen: dict[str, str] = {}
    for email, a in access.items():
        if not a.get("active"):
            chosen.setdefault(email, "deactivated")
    for email, a in sorted(access.items()):
        if a.get("active") and not a.get("licensed") and sum(c == "unlicensed" for c in chosen.values()) < 2:
            chosen.setdefault(email, "unlicensed")
    licensed = {e for e, a in access.items() if a.get("active") and a.get("licensed")}
    for project in sim.projects():
        for h in sim.browse_holders(project["key"]):
            kind, param = h.get("type"), h.get("parameter")
            if kind == "user" and by_name.get(param) in licensed:
                chosen.setdefault(by_name[param], "browse-user-holder")
            elif kind == "projectLead":
                lead = (sim.jira("GET", f"/rest/api/2/project/{project['key']}").get("lead") or {}).get("name")
                if by_name.get(lead) in licensed:
                    chosen.setdefault(by_name[lead], "project-lead")
            elif kind == "projectRole" and "role-member" not in chosen.values():
                role = sim.jira("GET", f"/rest/api/2/project/{project['key']}/role/{param}")
                for actor in role.get("actors") or []:
                    if actor.get("type") == "atlassian-user-role-actor" and by_name.get(actor.get("name")) in licensed:
                        chosen.setdefault(by_name[actor["name"]], "role-member")
                        break
            elif kind == "group" and "group-member" not in chosen.values():
                for member in sim.group_members(param):
                    if by_name.get(member) in licensed and by_name[member] not in chosen:
                        chosen[by_name[member]] = "group-member"
                        break
    views: dict[frozenset, list[str]] = defaultdict(list)
    for email in sorted(licensed - set(chosen)):
        views[frozenset(access[email]["jira_ids"])].append(email)
    distinct = sorted(views.items(), key=lambda kv: len(kv[0]))
    while len(chosen) < n and distinct:
        _, emails = distinct.pop(-1 if len(distinct) % 2 else 0)  # alternately the most and the fewest
        chosen.setdefault(emails[0], "member")
    rest = sorted(licensed - set(chosen))
    while len(chosen) < n and rest:
        chosen.setdefault(rest.pop(0), "member")
    return chosen


class _RateLimited(Exception):
    pass


def _login(client: PipeshubClient, email: str, password: str) -> str | None:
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


def _signed_in(client: PipeshubClient, email: str, token: str) -> SecondUser:
    graph_user = _wait_for_graph_user(client, email)
    return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                      email=email, token=token, base_url=client.base_url, timeout=client.timeout_seconds)


def _account(client: PipeshubClient, email: str, name: str, *, create: bool = True,
             passwords: Iterable[str | None] = ()) -> SecondUser | None:
    """A logged-in account with this e-mail: one that already signs in with the suite's password (or
    ``JIRA_DC_SIM_PEOPLE_PASSWORD``, or ``passwords``), else (``create``) a new one. None when it has a password this
    suite does not know, which it never overwrites: on a shared stack someone else signs in with it."""
    for attempt in range(6):
        try:
            for password in filter(None, (*passwords, os.getenv("JIRA_DC_SIM_PEOPLE_PASSWORD"), TEST_USER_PASSWORD)):
                token = _login(client, email, password)
                if token:
                    return _signed_in(client, email, token)
            if not create or _has_credentials(email):
                logger.warning("%s has no account this suite can sign in to; not probed", email)
                return None
            return source_user_account(client, email, name)
        except _RateLimited:
            if attempt == 5:
                raise
            time.sleep(30 * (attempt + 1))
    raise AssertionError("unreachable")


def _viewer(email: str, category: str, user: SecondUser) -> Viewer:
    return Viewer(email=email, expect_as=email, category=category,
                  get=lambda path, params=None, u=user: requests.get(
                      f"{u.base_url}{path}", headers=u.headers, params=params, timeout=u.timeout))


# ---- fixtures ------------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def jira_dc_sim() -> JiraDcSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Jira Data Center simulator this suite syncs from is not configured.",
                           secrets=[SIM_URL_ENV])
    sim = JiraDcSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    sim.reset()
    svc = next(u for u in sim.users() if u["idx"] == 0)
    sim.svc_email = svc["email"].lower()
    return sim


@pytest.fixture(scope="session")
def jira_dc_sim_people(jira_dc_sim: JiraDcSim, pipeshub_client: PipeshubClient) -> list[Viewer]:
    """The probed people: simulated Jira users with PipesHub accounts (kept after the session, as the other simulator
    suites do: a deleted e-mail cannot join the org again), the connector's own account, a PipesHub user who is not on
    the site, people the run names in ``JIRA_DC_SIM_EXTRA_PEOPLE`` who already sign in (with
    ``JIRA_DC_SIM_EXTRA_PASSWORD``; never created, never given a password), and the creator (the admin), who reaches
    what the connector's account reaches."""
    sim = jira_dc_sim
    pipeshub_client._ensure_access_token()
    domain = sim.svc_email.rsplit("@", 1)[-1]
    outsider = f"it-jdc-sim-outsider@{domain}"
    assert all((u["email"] or "").lower() != outsider for u in sim.users()), f"{outsider} is on the site"
    # More candidates than needed: a person whose account has someone else's password is passed over.
    chosen = {sim.svc_email: "sync-account", outsider: "not-on-site", **pick_people(sim, PEOPLE + 10)}
    people: list[Viewer] = []
    for email, category in chosen.items():
        if len(people) >= PEOPLE + 2:
            break
        user = _account(pipeshub_client, email, f"Jira DC sim {email.split('@')[0]}")
        if user is not None:
            people.append(_viewer(email, category, user))
    on_site = {(u["email"] or "").lower() for u in sim.users()}
    for email in filter(None, (e.strip().lower() for e in os.getenv("JIRA_DC_SIM_EXTRA_PEOPLE", "").split(","))):
        user = _account(pipeshub_client, email, email, create=False, passwords=[os.getenv("JIRA_DC_SIM_EXTRA_PASSWORD")])
        if user is not None:
            people.append(_viewer(email, "extra-on-site" if email in on_site else "extra-not-on-site", user))
    people.append(Viewer(email="creator (admin)", expect_as=sim.svc_email, category="creator",
                         get=lambda path, params=None: pipeshub_client.request("GET", path, params=params)))
    logger.info("Probed people: %s", {v.email: v.category for v in people})
    return people


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def jira_dc_sim_world(jira_dc_sim: JiraDcSim, jira_dc_sim_people: list[Viewer],
                            pipeshub_client: PipeshubClient, graph_provider: Any):
    """A connector over the world as built; the world is put back after the module."""
    jira_dc_sim.reset()
    world = JiraDcSimWorld(jira_dc_sim, pipeshub_client, graph_provider, jira_dc_sim_people)
    try:
        yield world
    finally:
        world.remove()
        jira_dc_sim.reset()
