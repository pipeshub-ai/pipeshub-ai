# pyright: ignore-file

"""Confluence Data Center against the connectors-simulator: who may read which page, as Data Center decides it.

The simulator (``connsim serve confluencedc``) serves the REST API the Confluence Data Center connector calls
(``/rest/api/...``: spaces and their permissions, pages, blog posts, view restrictions, comments, attachments, users,
nested groups, the audit log) and an oracle: ``/_sim/confluencedc/expected`` lists every page, blog post, comment and
attachment the connector's account can read, with the people Data Center lets read it (space View for a user, a
group, a nested group or anonymous; view restrictions inherited down the tree; "Can use"; disabled and deleted
accounts; confluence-administrators). Data Center's rule, not the connector's: the comparison then says whether
PipesHub serves each person exactly that.

Every probed person is a PipesHub account with the Data Center user's e-mail, logged in, and lists the connector's
records in the Knowledge Hub; a few listed and unlisted records are also opened (``GET
/api/v1/knowledgeBase/record/:id``), so a listing that disagrees with the access check fails too. The creator of the
connector reaches what the connector's account reaches. Pages, blog posts, comments and attachments are compared
kind by kind. The differences:

  LEAK         a person lists an item Data Center does not let them read
  DENIED       Data Center lets a person read an item in the sync's scope, PipesHub does not list it
  MISSING      an item in the sync's scope has no live record
  STALE        a record of an item that is gone, or outside the sync's scope, is still live or listed
  DUPLICATE    two live records for one item
  OPEN         opening a record disagrees with the listing (listed but refused, or unlisted but opened)
  UNSETTLED    opening a record answered neither 200 nor a refusal (a 5xx, an expired login)

Only reserved example domains (``*.example.com`` and the like) get new accounts: a simulated site can hold real
people, and nothing here may reach them. Other people are probed only when they already sign in with a password
the run is given (``CONFLUENCE_DC_SIM_EXTRA_PEOPLE``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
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

logger = logging.getLogger("confluence-dc-sim")

CONNECTOR_TYPE = "Confluence Data Center"
SIM_URL_ENV = "CONFLUENCE_DC_SIM_URL"
CONNECTOR_URL = os.getenv("CONFLUENCE_DC_SIM_CONNECTOR_URL", "http://confluencedc-sim").rstrip("/")
# The simulator keeps no secrets: a personal access token is ``pat-<username>``.
SYNC_TOKEN = os.getenv("CONFLUENCE_DC_SIM_TOKEN", "pat-svc-pipeshub-sync")
SYNC_TIMEOUT_SEC = int(os.getenv("CONFLUENCE_DC_SIM_SYNC_TIMEOUT_SEC", "1200"))
SETTLE_TIMEOUT_SEC = int(os.getenv("CONFLUENCE_DC_SIM_SETTLE_TIMEOUT_SEC", "120"))
SYNC_POLL_SEC = 5
SETTLE_POLL_SEC = 10
# Simulated people probed besides the connector's account, the outsider and the creator.
PEOPLE = int(os.getenv("CONFLUENCE_DC_SIM_PEOPLE", "16"))
OPENS_PER_PERSON = 3
LIST_CONCURRENCY = 4
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example")
MANUAL_INDEXING = {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}
KINDS = ("page", "blogpost", "comment", "attachment")
# PipesHub record type -> the oracle's kind.
KIND_OF = {"CONFLUENCE_PAGE": "page", "CONFLUENCE_BLOGPOST": "blogpost", "COMMENT": "comment",
           "INLINE_COMMENT": "comment", "FILE": "attachment"}


def is_example(email: str) -> bool:
    domain = email.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_DOMAINS)


def list_filter(operator: str, values: Iterable[str]) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": sorted(values)}


def date_filter(after: int | None = None, before: int | None = None) -> dict[str, Any]:
    return {"type": "datetime", "operator": "is_before" if after is None else "is_after",
            "value": {"start": after, "end": before}}


def storage(text: str) -> dict[str, Any]:
    return {"storage": {"value": f"<p>{text}</p>", "representation": "storage"}}


def _iso_ms(value: str | None) -> int:
    from datetime import datetime

    return int(datetime.fromisoformat(str(value)).timestamp() * 1000) if value else 0


def _patient(call: Callable[[], Any]) -> Any:
    """``call()``, again while the shared stack's API rate limit answers 429 or a proxy 502/503."""
    for attempt in range(8):
        try:
            result = call()
        except PipeshubClientError as exc:
            if not any(code in str(exc) for code in ("429", "502", "503")) or attempt == 7:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        if not isinstance(result, requests.Response) or result.status_code not in (429, 502, 503) or attempt == 7:
            return result
        retry = 5.0
        if result.status_code == 429:
            try:
                retry = float((result.json().get("error") or {}).get("retryAfter") or 5)
            except ValueError:
                pass
        time.sleep(retry + attempt)
    raise AssertionError("unreachable")


class ConfluenceDcSim:
    """The simulator: its control API (``/_sim/...``, never faulted) and Data Center's REST API as the sync account."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = requests.Session()
        self.svc_email = ""

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None, timeout=120)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def dc(self, method: str, path: str, *, ok: Iterable[int] = (200, 201, 204), **kwargs: Any) -> Any:
        """Data Center's own REST API, as the connector's account."""
        headers = kwargs.setdefault("headers", {})
        headers.setdefault("Accept", "application/json")
        headers["Authorization"] = f"Bearer {SYNC_TOKEN}"
        resp = self.http.request(method, f"{self.base_url}{path}", timeout=120, **kwargs)
        assert resp.status_code in tuple(ok), f"Data Center {method} {path}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else None

    def reset(self) -> None:
        """The world as built, with every knob and fault of an earlier test cleared."""
        self.call("DELETE", "/_sim/faults")
        self.call("POST", "/_sim/reset")

    def expected(self) -> dict[str, dict[str, Any]]:
        return self.call("GET", "/_sim/confluencedc/expected")["items"]

    def users(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/confluencedc/users")

    def change(self, kind: str, **body: Any) -> None:
        self.call("POST", "/_sim/confluencedc/change", {"kind": kind, **body})

    def knob(self, name: str, body: dict[str, Any]) -> None:
        self.call("PUT", f"/_sim/confluencedc/{name}", body)

    def content(self, space_key: str, kind: str) -> list[dict[str, Any]]:
        """Every current page or blog post of a space, with its history, version and ancestors."""
        out: list[dict[str, Any]] = []
        path: str | None = (f"/rest/api/content?spaceKey={space_key}&type={kind}&status=current"
                               "&expand=history,version,ancestors,space&limit=100")
        while path:
            body = self.dc("GET", path)
            out += body.get("results") or []
            path = (body.get("_links") or {}).get("next")
        return out

    def spaces(self, status: str = "current") -> list[dict[str, Any]]:
        return self.dc("GET", "/rest/api/space", params={"limit": 500, "status": status})["results"]

    def space_reads(self, key: str) -> list[dict[str, Any]]:
        """The space's View grants: ``{"type": user|group|anonymous, "name": ...}``."""
        perms = self.dc("GET", f"/rest/api/space/{key}/permissions")
        rows = perms if isinstance(perms, list) else perms.get("results") or perms.get("permissions") or []
        out = []
        for p in rows:
            op = p.get("operation") or {}
            if op.get("operationKey") == "read" and op.get("targetType") == "space":
                subject = p.get("subject") or {}
                out.append({"type": subject.get("type") or "anonymous",
                            "name": subject.get("name") or subject.get("username") or ""})
        return out


@dataclass
class Item:
    id: str
    kind: str
    name: str
    readers: frozenset[str]
    via: str | None = None  # the page or blog post a comment or attachment belongs to
    archived: bool = False


@dataclass
class World:
    """One snapshot of the source: every item the connector's account can read, who may read it, and where it is."""

    items: dict[str, Item]
    space_of: dict[str, str] = field(default_factory=dict)  # page/blog post id -> space key
    ancestors: dict[str, list[str]] = field(default_factory=dict)  # page id -> ancestor page ids, root first
    created: dict[str, int] = field(default_factory=dict)  # page/blog post id -> ms
    modified: dict[str, int] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(cls, sim: ConfluenceDcSim) -> World:
        world = cls(items={})
        for iid, x in sim.expected().items():
            world.items[str(iid)] = Item(id=str(iid), kind=x["kind"], name=x["name"],
                                         readers=frozenset(str(r).lower() for r in x["readers"]),
                                         via=str(x["via"]) if x.get("via") else None,
                                         archived=bool(x.get("archivedSpace")))
        for space in sim.spaces("current"):
            for kind in ("page", "blogpost"):
                for c in sim.content(space["key"], kind):
                    cid = str(c["id"])
                    world.space_of[cid] = (c.get("space") or {}).get("key") or space["key"]
                    world.ancestors[cid] = [str(a["id"]) for a in c.get("ancestors") or []]
                    world.created[cid] = _iso_ms((c.get("history") or {}).get("createdDate"))
                    world.modified[cid] = _iso_ms((c.get("version") or {}).get("when"))
                    world.titles[cid] = c.get("title") or ""
        return world

    def owner(self, item: Item) -> str:
        """The page or blog post an item is (or belongs to)."""
        return item.via if item.via else item.id

    def by_title(self, title: str) -> str:
        return next(i for i, t in self.titles.items() if t == title)


@dataclass
class Viewer:
    """Someone who lists and opens records: a probed account, or the connector's creator (the admin client)."""

    email: str
    get: Callable[..., requests.Response]
    expect_as: str  # whose Data Center view this person should get (the creator gets the connector account's)
    category: str = ""


Scope = Callable[[World, str], bool]  # (world, page or blog post id) -> in the sync's scope


def everything(world: World, owner: str) -> bool:
    return True


class ConfluenceDcSimWorld:
    """One connector over the simulator, and the comparison of what PipesHub serves with what Data Center shows."""

    def __init__(self, sim: ConfluenceDcSim, client: PipeshubClient, graph: Any, people: list[Viewer]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.people = people
        self.connector_id: str | None = None
        self.scope: Scope = everything
        self.known_seen: list[dict[str, Any]] = []
        self._fault_rules: list[dict[str, Any]] = []

    # ---- the connector -------------------------------------------------------------------------------

    def _config(self, filters: dict[str, Any] | None, indexing: dict[str, Any] | None) -> dict[str, Any]:
        return {"auth": {"authType": "API_TOKEN", "baseUrl": CONNECTOR_URL, "apiToken": SYNC_TOKEN},
                "filters": {"sync": {"values": filters or {}}, "indexing": indexing or MANUAL_INDEXING}}

    async def start(self, *, filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None,
                    scope: Scope = everything) -> str | None:
        self.scope = scope
        instance = _patient(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"confluence-dc-sim-{uuid.uuid4().hex[:8]}", scope="team",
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
        if not self.connector_id or os.getenv("CONFLUENCE_DC_SIM_KEEP_CONNECTOR") == "1":
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                _patient(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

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
        outcome = await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))
        assert str(outcome).lower() == "succeeded", f"sync of {self.connector_id} ended {outcome!r}"
        return outcome

    async def records(self) -> list[dict[str, Any]]:
        """Live records of the connector, placeholders (ancestors outside the scope) left out."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, ext: r.externalRecordId, "
                "type: r.recordType, name: r.recordName, deleted: r.isDeleted, placeholder: r.isPlaceholder, "
                "indexing: r.indexingStatus, revision: r.externalRevisionId}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS ext, r.recordType AS "
                "type, r.recordName AS name, r.isDeleted AS deleted, r.isPlaceholder AS placeholder, "
                "r.indexingStatus AS indexing, r.externalRevisionId AS revision", params)
        return [r for r in rows or [] if not r.get("deleted") and not r.get("placeholder")]

    async def record_of(self, external_id: str) -> dict[str, Any] | None:
        wanted = {_norm(external_id)}
        return next((r for r in await self.records() if _norm(r["ext"]) in wanted), None)

    # ---- the source ----------------------------------------------------------------------------------

    def create(self, space_key: str, title: str, text: str, *, kind: str = "page",
               parent: str | None = None) -> str:
        body: dict[str, Any] = {"type": kind, "title": title, "space": {"key": space_key}, "body": storage(text)}
        if parent:
            body["ancestors"] = [{"id": parent}]
        return str(self.sim.dc("POST", "/rest/api/content", json=body)["id"])

    def current(self, content_id: str) -> dict[str, Any]:
        return self.sim.dc("GET", f"/rest/api/content/{content_id}", params={"expand": "version,body.storage"})

    def update(self, content_id: str, *, title: str | None = None, text: str | None = None,
               parent: str | None = None) -> None:
        """A new version (status current: this also restores trashed content)."""
        now = self.current(content_id)
        body: dict[str, Any] = {"type": now["type"], "status": "current", "title": title or now["title"],
                                "version": {"number": int(now["version"]["number"]) + 1}}
        if text is not None:
            body["body"] = storage(text)
        if parent:
            body["ancestors"] = [{"id": parent}]
        self.sim.dc("PUT", f"/rest/api/content/{content_id}", json=body)

    def trash(self, content_id: str) -> dict[str, Any]:
        """Into the space trash; returns the content as it was, for ``restore``."""
        before = self.current(content_id)
        self.sim.dc("DELETE", f"/rest/api/content/{content_id}", ok=(204,))
        return before

    def restore(self, before: dict[str, Any]) -> None:
        """Back from the trash, as Data Center does it: a new version with status current. (The simulator does not
        serve trashed content by id, so the version comes from before the trash.)"""
        self.sim.dc("PUT", f"/rest/api/content/{before['id']}", json={
            "type": before["type"], "status": "current", "title": before["title"],
            "version": {"number": int(before["version"]["number"]) + 1}})

    def purge(self, content_id: str) -> None:
        self.sim.dc("DELETE", f"/rest/api/content/{content_id}", params={"status": "trashed"}, ok=(204,))

    def comment(self, content_id: str, text: str) -> str:
        return str(self.sim.dc("POST", "/rest/api/content", json={
            "type": "comment", "container": {"id": content_id, "type": "page"}, "body": storage(text)})["id"])

    def attach(self, content_id: str, name: str, data: bytes, media_type: str = "text/plain") -> str:
        body = self.sim.dc("POST", f"/rest/api/content/{content_id}/child/attachment",
                           files={"file": (name, data, media_type)}, data={"minorEdit": "true"},
                           headers={"X-Atlassian-Token": "nocheck"})
        return str(body["results"][0]["id"])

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

    # ---- the comparison --------------------------------------------------------------------------------

    def _in_scope(self, world: World, item: Item) -> bool:
        owner = world.owner(item)
        return not item.archived and owner in world.space_of and self.scope(world, owner)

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
        """The differences, and per probed person the number of items of each kind they should list."""
        world = world or World.read(self.sim)
        scoped = {i: it for i, it in world.items.items() if self._in_scope(world, it)}
        records = await self.records()
        problems: list[dict[str, Any]] = []

        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[_norm(r["ext"])].append(r)
        problems += [{"type": "DUPLICATE", "id": ext, "kind": KIND_OF.get(rs[0]["type"], rs[0]["type"])}
                     for ext, rs in by_ext.items() if len(rs) > 1]
        problems += [{"type": "MISSING", "kind": it.kind, "item": it.name, "id": i}
                     for i, it in sorted(scoped.items()) if _norm(i) not in by_ext]
        item_of = {r["id"]: scoped.get(_norm_back(r["ext"], scoped)) for r in records}
        problems += [{"type": "STALE", "kind": KIND_OF.get(r["type"], r["type"]), "record": r["name"], "id": r["ext"]}
                     for r in records if item_of[r["id"]] is None]
        record_of_item = {_norm(r["ext"]): r["id"] for r in records}

        gate = asyncio.Semaphore(LIST_CONCURRENCY)

        async def listing(viewer: Viewer) -> set[str]:
            async with gate:
                return await asyncio.to_thread(self._listed, viewer)

        listed = await asyncio.gather(*(listing(v) for v in self.people))
        live = set(item_of)
        counts: dict[str, Counter] = {}
        for viewer, seen in zip(self.people, listed):
            want = {i for i, it in scoped.items() if viewer.expect_as in it.readers}
            counts[viewer.email] = Counter(scoped[i].kind for i in want)
            problems += [{"type": "STALE", "user": viewer.email, "record": rid}
                         for rid in sorted(seen - live)[:5]]  # listed, but not a live record of this connector
            for rid in seen & live:
                it = item_of[rid]
                if it is not None and it.id not in want:
                    problems.append({"type": "LEAK", "user": viewer.email, "kind": it.kind, "item": it.name,
                                     "id": it.id})
            for i in sorted(want):
                rid = record_of_item.get(_norm(i))
                if rid and rid not in seen:
                    problems.append({"type": "DENIED", "user": viewer.email, "kind": scoped[i].kind,
                                     "item": scoped[i].name, "id": i})
            problems += await self._open_probe(viewer, seen & live, live - seen)
        facts = self._facts(world)
        facts["why"] = self._why_denied(world, facts, problems)
        for p in problems:
            bug = _known_bug(p, facts)
            if bug:
                p["bug"] = bug
        return problems, counts

    def _why_denied(self, world: World, facts: dict[str, Any],
                    problems: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
        """(person, page or blog post) -> how Data Center lets them read it (``/_sim/confluencedc/explain``:
        ``account|space ways|restriction``), for every DENIED difference."""
        asked: dict[str, set[str]] = defaultdict(set)
        for p in problems:
            user = facts["expect_as"].get(p.get("user", ""), p.get("user", ""))
            if p["type"] == "DENIED" and p.get("id") in world.items:
                asked[user].add(world.owner(world.items[p["id"]]))
        usernames = {u["email"].lower(): u["username"] for u in self.sim.users() if u["email"]}
        out: dict[tuple[str, str], str] = {}
        for user, owners in asked.items():
            if user not in usernames:
                continue
            got = self.sim.call("POST", "/_sim/confluencedc/explain",
                                {"user": usernames[user], "ids": [int(o) for o in sorted(owners)]})["items"]
            out |= {(user, o): why for o, why in got.items()}
        return out

    def _facts(self, world: World) -> dict[str, Any]:
        """What the known-bug rules need: disabled accounts, confluence-administrators, attachments per page."""
        users = self.sim.users()
        disabled = {u["email"].lower() for u in users if u["email"] and (not u["active"] or u["deleted"])}
        sample = next(iter(world.space_of), None)
        admins: set[str] = set()
        by_email = {u["email"].lower(): u for u in users if u["email"]}
        for email in {v.expect_as for v in self.people}:
            u = by_email.get(email)
            if u and sample and self.sim.call("POST", "/_sim/confluencedc/explain", {
                    "user": u["username"], "ids": [int(sample)]})["items"].get(sample, "").startswith("admin|"):
                admins.add(email)
        attachments = Counter(it.via for it in world.items.values() if it.kind == "attachment")
        attachment_page = {i: it.via for i, it in world.items.items() if it.kind == "attachment"}
        expect_as = {v.email: v.expect_as for v in self.people}
        owner_of = {i: world.owner(it) for i, it in world.items.items()}
        return {"disabled": disabled, "admins": admins, "attachments": attachments, "owner_of": owner_of,
                "attachment_page": attachment_page, "expect_as": expect_as}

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
        """Every probed person lists exactly the items Data Center lets them read, within the sync's scope, kind by
        kind; nothing missing, stale or stored twice. Returns per person the expected count of each kind.

        ``known`` names (a ``KNOWN_BUGS`` key) the differences a known PipesHub bug causes, beyond the default rules:
        they do not fail this check, and are kept in ``self.known_seen`` for the test to turn into an xfail (or a
        failure once the bug is fixed, see ``xfail_known``)."""
        extra = known or (lambda problem: None)

        def known(problem: dict[str, Any]) -> bool:  # a KNOWN_BUGS name, from the default rules or the test's own
            problem.setdefault("bug", extra(problem))
            if not problem["bug"]:
                del problem["bug"]
            return "bug" in problem

        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems, counts = await self.differences()
            unknown = [p for p in problems if not known(p)]
            if not unknown or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        self.known_seen += [p for p in problems if known(p)]
        if unknown and os.getenv("CONFLUENCE_DC_SIM_DUMP_DIR"):  # every difference, for a person to read
            import json
            from pathlib import Path

            Path(os.environ["CONFLUENCE_DC_SIM_DUMP_DIR"], f"diff-{self.connector_id}-{int(time.time())}.json").write_text(
                json.dumps({"label": label, "people": {v.email: v.category for v in self.people}, "problems": problems}))
        assert not unknown, (
            f"{label}: PipesHub differs from Confluence Data Center in {len(unknown)} way(s) "
            f"({dict(Counter((p['type'], p.get('kind', '')) for p in unknown))}): {unknown[:25]}")
        logger.info("%s: parity for %d people: %s (known bug: %d)", label, len(counts),
                    {e: dict(c) for e, c in counts.items()}, len(self.known_seen))
        return counts


# Known PipesHub bugs (CONFLUENCE_DC_SIM_ITS.md, "Known bugs"): the differences each one causes.
KNOWN_BUGS = {
    "disabled-user-keeps-access": (
        "A disabled Data Center account keeps every grant it had: the connector lists users with /rest/api/user/list, "
        "which names disabled users too, and group member lists keep them, so nothing removes their access "
        "(confluence_datacenter/connector.py _sync_users, _transform_to_app_user)"),
    "administrators-miss-restricted-pages": (
        "confluence-administrators read every space and every view-restricted page in Data Center; the connector "
        "grants a space only to its View grants and a restricted page only to the people and groups its restrictions "
        "name (confluence_datacenter/connector.py _fetch_space_permissions, "
        "_transform_page_restriction_to_permissions)"),
    "anonymous-space-view-ignored": (
        "Anonymous View on a space lets every logged-in user read it in Data Center; the connector skips the "
        "anonymous grant, so people who read the space only through it are denied "
        "(confluence_datacenter/connector.py _transform_v1_space_permission_entry, `subject_type == \"anonymous\"`)"),
    "restriction-lists-not-paged": (
        "Only the first page of a view restriction's user and group lists is read: people and groups named further "
        "down lose the page (confluence_datacenter/connector.py _transform_page_restriction_to_permissions reads "
        "`results` once, never `start`/`_links.next`)"),
    "nested-members-from-member-list-only": (
        "Group members come only from /rest/api/group/{name}/member; when Data Center lists a group's own members "
        "without its sub-groups' (CONFSERVER-101503), people who read through a nested group lose access: the "
        "connector never reads /group/{name}/groupmember (confluence_datacenter/connector.py _fetch_group_members)"),
    "comment-pages-follow-next-link": (
        "Comment pages are read by the start of `_links.next`; a server that caps the page below the limit asked "
        "for and names the next page by that limit skips rows, and the full sync then leaves the comments it did "
        "not see live but readable by nobody (confluence_datacenter/connector.py _fetch_comments_recursive)"),
    "new-comment-on-unchanged-page": (
        "A comment added to a page that did not change otherwise never arrives with an incremental sync: the sync "
        "lists pages by lastModified and reads comments only of those, and a new comment gives its page no new "
        "version (confluence_datacenter/connector.py _sync_content; no comment or attachment listing by date)"),
    "attachments-past-the-first-25": (
        "A page with more attachments than the expanded children.attachment list holds (25) keeps only those: the "
        "connector fetches the rest only when results are fewer than `size`, but `size` is the length of that list "
        "(confluence_datacenter/connector.py, the `len(inline_attachments) < attachment_size` check in _sync_content)"),
}


def _known_bug(p: dict[str, Any], facts: dict[str, Any]) -> str | None:
    user = facts["expect_as"].get(p.get("user", ""), p.get("user", ""))
    if p["type"] == "LEAK" and user in facts["disabled"]:
        return "disabled-user-keeps-access"
    why = facts["why"].get((user, facts["owner_of"].get(p.get("id"))), "") if p["type"] == "DENIED" else ""
    account, ways, restriction = (why.split("|") + ["", "", ""])[:3]
    if account == "admin" and (ways == "none" or restriction == "denied"):
        return "administrators-miss-restricted-pages"
    if ways == "anonymous":
        return "anonymous-space-view-ignored"
    if p["type"] in ("MISSING", "DENIED") and p.get("kind") == "attachment" and             facts["attachments"][facts["attachment_page"].get(p.get("id"))] > 25:
        return "attachments-past-the-first-25"
    return None


class KnownBug(Exception):
    """Raised when only known bugs' differences were left: a strict xfail(raises=KnownBug) turns red once fixed."""


def raise_known(world: ConfluenceDcSimWorld, only: str | None = None) -> None:
    """Raise KnownBug when the known bugs (or only the one named) caused differences."""
    seen = sorted({p["bug"] for p in world.known_seen if only in (None, p["bug"])})
    if seen:
        raise KnownBug("; ".join(f"{b} ({sum(1 for p in world.known_seen if p['bug'] == b)}): {KNOWN_BUGS[b]}"
                                 for b in seen))


# Met by nearly every check of the whole site, and held to a strict xfail by TC-CDCSIM-ACC-001: other tests tolerate
# them without xfailing, so they still pass on what they are about.
TRACKED_BY_ACC_001 = {"disabled-user-keeps-access", "administrators-miss-restricted-pages",
                      "attachments-past-the-first-25"}


def xfail_known(world: ConfluenceDcSimWorld) -> None:
    """Every difference left was a known bug's: xfail naming them (the parity check already failed on any other)."""
    seen = sorted({p["bug"] for p in world.known_seen} - TRACKED_BY_ACC_001)
    world.known_seen = []
    if seen:
        pytest.xfail("known PipesHub bug(s): " + "; ".join(f"{b}: {KNOWN_BUGS[b]}" for b in seen))


def _norm(external_id: Any) -> str:
    """Attachments are ``att<digits>`` in Data Center; accept a record stored without the prefix too."""
    s = str(external_id)
    return s.removeprefix("att")


def _norm_back(external_id: Any, items: dict[str, Item]) -> str | None:
    s = str(external_id)
    for candidate in (s, f"att{s}", s[3:] if s.startswith("att") else None):
        if candidate and candidate in items:
            return candidate
    return None


# ---- people ----------------------------------------------------------------------------------------------------


def pick_people(sim: ConfluenceDcSim, world: World, n: int = PEOPLE) -> dict[str, str]:
    """``e-mail -> category``: one person per way of reading the oracle can tell apart (confluence-administrators,
    only through a nested group, a team-only space, a personal space's owner, named on a view restriction),
    unlicensed and disabled accounts, then the readers with the most and the fewest items, up to ``n``. Example
    domains only."""
    users = [u for u in sim.users() if u["email"] and is_example(u["email"]) and u["idx"] != 0]
    reads = Counter(r for it in world.items.values() for r in it.readers)
    chosen: dict[str, str] = {}
    total = len(world.items)
    for u in users:
        if u["active"] and u["canUse"] and reads[u["email"].lower()] == total:
            chosen.setdefault(u["email"].lower(), "reads-everything")
            break
    for u in users:
        if u["active"] and not u["canUse"]:
            chosen.setdefault(u["email"].lower(), "unlicensed")
    for u in [u for u in users if not u["active"]][:2]:
        chosen.setdefault(u["email"].lower(), "disabled")
    personal = {s["key"][1:]: s["key"] for s in sim.spaces() if s.get("type") == "personal"}
    for u in users:
        if u["username"] in personal:
            chosen.setdefault(u["email"].lower(), "personal-space-owner")
    # One page per space, explained for every candidate: how each reads it.
    sample = {}
    for owner, key in world.space_of.items():
        sample.setdefault(key, owner)
    ways: dict[str, set[str]] = {}
    for u in users:
        if not (u["active"] and u["canUse"]):
            continue
        explained = sim.call("POST", "/_sim/confluencedc/explain",
                             {"user": u["username"], "ids": [int(i) for i in sample.values()]})["items"]
        ways[u["email"].lower()] = {part for x in explained.values() for part in x.split("|")[1].split(",")}
    for way, category in (("nested-group", "nested-group"), ("user", "space-user-grant"),
                          ("anonymous", "anonymous-space")):
        for email, got in ways.items():
            if way in got:
                chosen.setdefault(email, category)
                break
    # Named on a view restriction: reads an item that fewer than half its space's readers may read.
    space_readers: dict[str, set[str]] = defaultdict(set)
    for it in world.items.values():
        space_readers[world.space_of.get(world.owner(it), "")] |= it.readers
    named = {r for it in world.items.values()
             if len(it.readers) * 2 < len(space_readers[world.space_of.get(world.owner(it), "")])
             for r in it.readers if reads[r] < total}
    for email in sorted(ways):
        if email in named and email not in chosen:
            chosen.setdefault(email, "named-on-restriction")
            break
    members = sorted((reads[e], e) for e in ways if e not in chosen)
    while len(chosen) < n and members:
        _, email = members.pop(-1 if len(members) % 2 else 0)  # alternately the most and the fewest
        chosen.setdefault(email, "member")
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
    ``CONFLUENCE_DC_SIM_PEOPLE_PASSWORD``, or ``passwords``), else (``create``) a new one. None when it has a password
    this suite does not know, which it never overwrites: on a shared stack someone else signs in with it."""
    for attempt in range(6):
        try:
            for password in filter(None, (*passwords, os.getenv("CONFLUENCE_DC_SIM_PEOPLE_PASSWORD"),
                                          TEST_USER_PASSWORD)):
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
def confluence_dc_sim() -> ConfluenceDcSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Confluence Data Center simulator this suite syncs from is not configured.",
                           secrets=[SIM_URL_ENV])
    sim = ConfluenceDcSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    sim.reset()
    svc = next(u for u in sim.users() if u["idx"] == 0)
    sim.svc_email = svc["email"].lower()
    return sim


@pytest.fixture(scope="session")
def confluence_dc_sim_people(confluence_dc_sim: ConfluenceDcSim, pipeshub_client: PipeshubClient) -> list[Viewer]:
    """The probed people: simulated Data Center users with PipesHub accounts (kept after the session, as the other
    simulator suites do: a deleted e-mail cannot join the org again), the connector's own account, a PipesHub user who
    is not on the site, people the run names in ``CONFLUENCE_DC_SIM_EXTRA_PEOPLE`` who already sign in (with
    ``CONFLUENCE_DC_SIM_EXTRA_PASSWORD``; never created, never given a password), and the
    creator (the admin), who reaches what the connector's account reaches."""
    sim = confluence_dc_sim
    pipeshub_client._ensure_access_token()
    world = World.read(sim)
    domain = sim.svc_email.rsplit("@", 1)[-1]
    outsider = f"it-cdc-sim-outsider@{domain}"
    assert all(u["email"].lower() != outsider for u in sim.users()), f"{outsider} is on the site"
    # More candidates than needed: a person whose account has someone else's password is passed over.
    chosen = {sim.svc_email: "sync-account", outsider: "not-on-site", **pick_people(sim, world, PEOPLE + 10)}
    people: list[Viewer] = []
    for email, category in chosen.items():
        if len(people) >= PEOPLE + 2:
            break
        user = _account(pipeshub_client, email, f"Confluence DC sim {email.split('@')[0]}")
        if user is not None:
            people.append(_viewer(email, category, user))
    on_site = {u["email"].lower() for u in sim.users() if u["email"]}
    for email in filter(None, (e.strip().lower() for e in os.getenv("CONFLUENCE_DC_SIM_EXTRA_PEOPLE", "").split(","))):
        user = _account(pipeshub_client, email, email, create=False,
                        passwords=[os.getenv("CONFLUENCE_DC_SIM_EXTRA_PASSWORD")])
        if user is not None:
            people.append(_viewer(email, "extra-on-site" if email in on_site else "extra-not-on-site", user))
    people.append(Viewer(email="creator (admin)", expect_as=sim.svc_email, category="creator",
                         get=lambda path, params=None: pipeshub_client.request("GET", path, params=params)))
    logger.info("Probed people: %s", {v.email: v.category for v in people})
    return people


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def confluence_dc_sim_world(confluence_dc_sim: ConfluenceDcSim, confluence_dc_sim_people: list[Viewer],
                                  pipeshub_client: PipeshubClient, graph_provider: Any):
    """A connector over the world as built; the world is put back after the module."""
    confluence_dc_sim.reset()
    world = ConfluenceDcSimWorld(confluence_dc_sim, pipeshub_client, graph_provider, confluence_dc_sim_people)
    try:
        yield world
    finally:
        world.remove()
        confluence_dc_sim.reset()
