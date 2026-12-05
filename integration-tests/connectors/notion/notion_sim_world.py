# pyright: ignore-file

"""Notion against the connectors-simulator: a workspace the test builds, and who may read what.

The simulator answers Notion's public API and keeps, outside it, Notion's access model (``/_sim/notion/access``):
teamspaces open to every member or restricted to theirs, private pages, pages shared with a member or a guest,
published pages, removed people. Notion's API tells an integration none of this, so the connector has two modes:

- ``workspace``: every member the workspace lists (``/v1/users``: members with an e-mail, never guests) reads
  every page and data source shared with the integration. The connector's model, not Notion's.
- ``per_user``: each person connects their own Notion account (a personal access token here); a page reaches a
  person only when their own token lists it. Notion's model, for the people who connected.

Each test builds its own tree at the workspace level (through an OAuth token, the only kind of integration Notion
lets create workspace pages), gives it its own internal integration (``it``, the connector's token, shared with
the roots that are "shared with the integration") and a second one shared with every root (``all``, the oracle's
view in per-user mode, and the token the test writes with). People are added to the workspace through the control
API; each probed one is a PipesHub account with the same e-mail. After a sync every probed person opens every live
record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on):

  LEAK       a person opens a record the mode's model does not let them read
  DENIED     the model lets a person read a record and PipesHub refuses it
  MISSING    a page or data source the model says the connector must hold has no live record
  STALE      a record of a page that is gone (trashed, unshared, moved out) still opens for someone
  DUPLICATE  two live records for one page or data source
  UNSETTLED  opening a record answered neither 200 nor a refusal

Per-user tests restrict, for their duration, every other workspace-level page and database of the simulator
(nobody reads them then), so a person's own token lists only the test's tree: the connector reads at three
requests a second, and a pass over a whole simulated workspace per person would take an hour. Personal tokens see
nothing else that way; integrations (the other suites' and any live connector's) are not affected by the access
model at all. Only reserved example domains get PipesHub accounts.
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
from typing import Any

import local_auth
import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from config import TEST_USER_PASSWORD
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    _wait_for_graph_user,
    source_user_account,
)
from helper.source_credentials import source_unavailable

logger = logging.getLogger("notion-sim")

SIM_URL_ENV = "NOTION_SIM_URL"
NOTION_VERSION = "2025-09-03"
SYNC_TIMEOUT_SEC = int(os.getenv("NOTION_SIM_SYNC_TIMEOUT_SEC", "1200"))
SETTLE_TIMEOUT_SEC = int(os.getenv("NOTION_SIM_SETTLE_TIMEOUT_SEC", "120"))
SYNC_POLL_SEC = 3
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
DOMAIN = "simcorp.example.com"
MANUAL_INDEXING = {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}
# The slow cases (several per-user passes, a hundred extra pages) run only in the long variant: a dispatch of
# notion_sim sets it, the nightly shard runs the rest.
LONG = pytest.mark.skipif(os.getenv("NOTION_SIM_LONG") != "1", reason="long variant: set NOTION_SIM_LONG=1")
# Distinguishes this suite's fault rules in the simulators' shared fault file: only these are ever removed.
FAULT_SEED = 731_731


def _patient(call: Callable[[], Any]) -> Any:
    """``call()``, again while a shared stack answers 429 / 502 / 503 (as a response or a client error)."""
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
        time.sleep(5 * (attempt + 1))
    raise AssertionError("unreachable")


def title_prop(text: str) -> dict[str, Any]:
    return {"title": [{"type": "text", "text": {"content": text}}]}


def paragraph(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]}}


class NotionSim:
    """The simulator: its control API (``/_sim/...``, never faulted) and Notion's API with a given token."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None, timeout=120)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def api(self, token: str, method: str, path: str, body: object = None, ok: Iterable[int] = (200,)) -> Any:
        headers = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
        for attempt in range(6):
            resp = self.http.request(method, f"{self.base_url}/v1{path}", json=body, headers=headers, timeout=120)
            if resp.status_code not in (429, 503):
                break
            time.sleep(float(resp.headers.get("Retry-After") or 1) + attempt)
        assert resp.status_code in tuple(ok), f"Notion {method} {path}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else None

    # ---- people, sharing and access (control API) ----------------------------------------------------------

    def member(self, email: str, name: str, *, guest: bool = False, active: bool = True) -> dict[str, Any]:
        return self.call("POST", "/_sim/notion/members", {"email": email, "name": name, "guest": guest,
                                                          "active": active})

    def set_access(self, node_id: str, **change: Any) -> None:
        self.call("POST", "/_sim/notion/access", {"node_id": node_id, **change})

    def share(self, node_id: str, integration_id: str, shared: bool = True) -> None:
        self.call("POST", "/_sim/notion/shares", {"node_id": node_id, "integration_id": integration_id,
                                                  "shared": shared})

    def integration(self, name: str, token: str, shares: list[str]) -> str:
        return self.call("POST", "/_sim/notion/integrations", {"name": name, "tokens": [token], "shares": shares})["id"]

    def oauth_token(self) -> str:
        """A public integration's token: the only kind Notion lets create a page at the workspace level."""
        redirect = "http://localhost/notion-sim-it"
        resp = self.http.get(f"{self.base_url}/v1/oauth/authorize", allow_redirects=False, timeout=60, params={
            "client_id": "notion-sim-it", "redirect_uri": redirect, "response_type": "code", "state": "it"})
        code = requests.utils.urlparse(resp.headers["location"]).query.split("code=")[1].split("&")[0]
        token = self.http.post(f"{self.base_url}/v1/oauth/token", auth=("notion-sim-it", "secret"), timeout=60,
                               json={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect})
        token.raise_for_status()
        return token.json()["access_token"]

    def pat(self, email: str) -> str:
        return self.call("POST", "/_sim/notion/pats", {"email": email})["token"]

    def revoke_pat(self, token: str) -> None:
        self.call("DELETE", f"/_sim/notion/pats/{token}")

    def expected(self, integration_id: str) -> dict[str, Any]:
        return self.call("GET", "/_sim/notion/expected", integration=integration_id)

    def readers(self, integration_id: str) -> dict[str, set[str]]:
        """Per page and data source the integration sees, who reads it in Notion (by e-mail)."""
        report = self.call("GET", "/_sim/notion/access", integration=integration_id)
        return {r["id"]: set(r["readers"]) for r in report["records"]}

    def people(self) -> dict[str, dict[str, Any]]:
        """Active people by e-mail, with ``guest``."""
        report = self.call("GET", "/_sim/notion/access")
        return {p["email"].lower(): p for p in report["people"]}

    # ---- faults: only this suite's rules, in the fault file every simulator on the host shares ------------------

    def add_faults(self, *rules: dict[str, Any]) -> None:
        config = self.call("GET", "/_sim/faults") or {}
        tagged = [{**r, "trigger": {**r.get("trigger", {}), "seed": FAULT_SEED}} for r in rules]
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(config.get("rules") or []) + tagged})

    def clear_faults(self) -> list[dict[str, Any]]:
        """Remove this suite's rules; the log entries of the rules that fired."""
        config = self.call("GET", "/_sim/faults") or {}
        rules = list(config.get("rules") or [])
        mine = {i for i, r in enumerate(rules) if (r.get("trigger") or {}).get("seed") == FAULT_SEED}
        fired = [e for e in self.call("GET", "/_sim/faults/log") or [] if e.get("rule") in mine]
        if mine:
            kept = [r for i, r in enumerate(rules) if i not in mine]
            self.call("PUT", "/_sim/faults", {"enabled": bool(config.get("enabled")) and bool(kept), "rules": kept})
        return fired


# ---- the tree a test builds -----------------------------------------------------------------------------------

# People: key -> (Notion role, PipesHub account). Roles: member, guest, inactive (removed before the first sync),
# none (not in the workspace at all). PipesHub and the simulator both keep e-mails in lower case.
PEOPLE: dict[str, tuple[str, bool]] = {
    "owner": ("member", True),       # in the closed and the private teamspace
    "closed": ("member", True),      # in the closed teamspace
    "private": ("member", True),     # granted a private page in the open teamspace
    "plain": ("member", True),       # an ordinary member
    "rows": ("member", True),        # granted the restricted database row
    "mover": ("member", True),       # changes: granted, revoked, made a guest
    "leaver": ("member", True),      # removed from the workspace by some tests
    "nopat": ("member", True),       # never connects their own account
    "noaccount": ("member", False),  # a member with no PipesHub account
    "guest1": ("guest", True),       # shared a page in the closed teamspace
    "guest2": ("guest", True),       # shared a page in the open teamspace
    "guest0": ("guest", True),       # a guest nothing is shared with
    "gone": ("inactive", True),      # removed from the workspace before the first sync
    "outsider": ("none", True),      # a PipesHub user who is not in the Notion workspace
}


def email_of(key: str) -> str:
    return f"nsim-{key}@{DOMAIN}"



@dataclass
class Tree:
    """The ids of what a test built, by key."""

    run: str
    ids: dict[str, str] = field(default_factory=dict)
    data_sources: dict[str, str] = field(default_factory=dict)  # database key -> its data source id

    def __getitem__(self, key: str) -> str:
        return self.ids.get(key) or self.data_sources[key]


# (key, parent key or None for the workspace level, kind). Roots: open, closed (members of the closed teamspace),
# private (one member), unshared (not shared with the connector's integration; one page under it is).
LAYOUT: list[tuple[str, str | None, str]] = [
    ("open", None, "page"),
    ("open_a", "open", "page"),
    ("open_a1", "open_a", "page"),
    ("open_a2", "open_a1", "page"),
    ("private_page", "open", "page"),
    ("private_child", "private_page", "page"),
    ("guest2_page", "open", "page"),
    ("tasks", "open", "database"),
    ("row1", "tasks", "row"),
    ("row2", "tasks", "row"),
    ("closed", None, "page"),
    ("closed_a", "closed", "page"),
    ("closed_a1", "closed_a", "page"),
    ("guest1_page", "closed", "page"),
    ("private_ts", None, "page"),
    ("secret", "private_ts", "page"),
    ("published", "private_ts", "page"),
    ("unshared", None, "page"),
    ("unshared_a", "unshared", "page"),
    ("direct", "unshared", "page"),
]
# What is shared with the connector's integration.
SHARED_ROOTS = ("open", "closed", "private_ts", "direct")
TITLES = {"open_a": "Handbook ünïcödé 日本語", "secret": "Secret / plan \"v1\"", "published": "Published notes",
          "row2": "Restricted row"}


class NotionSimWorld:
    """One test's tree, its connector, and the comparison between them."""

    def __init__(self, sim: NotionSim, client: PipeshubClient, graph: Any, people: dict[str, Any]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.people = people  # PipesHub e-mail (lower) -> SecondUser-like (base_url, headers, timeout)
        self.run = uuid.uuid4().hex[:8]
        self.tree = Tree(self.run)
        self.it_token = f"nsim-it-{self.run}"
        self.all_token = f"nsim-all-{self.run}"
        self.it_id = ""
        self.all_id = ""
        self.connector_id: str | None = None
        self.mode = "workspace"
        self.connected: dict[str, str] = {}  # PipesHub e-mail -> the personal token they connected
        self.restricted_others: list[str] = []
        self.gone_ids: set[str] = set()  # pages and data sources of this tree no sync may hold any more

    # ---- building ------------------------------------------------------------------------------------------

    def build(self, *, extra_pages: int = 0) -> Tree:
        """The workspace people and the tree, shared and restricted as LAYOUT and the access cases say."""
        for key, (role, _) in PEOPLE.items():
            if role != "none":
                self.sim.member(email_of(key), f"Nsim {key}", guest=role == "guest", active=role != "inactive")
        oauth = self.sim.oauth_token()
        for key, parent, kind in LAYOUT:
            title = f"NSIM {self.run} {TITLES.get(key, key)}"
            token = oauth if parent is None else self.all_token
            if parent is None:
                made = self.sim.api(token, "POST", "/pages", {"parent": {"type": "workspace", "workspace": True},
                                                             "properties": {"title": title_prop(title)}})
                self.tree.ids[key] = made["id"]
                if not self.all_id:
                    self.all_id = self.sim.integration(f"Nsim all {self.run}", self.all_token, [made["id"]])
                else:
                    self.sim.share(made["id"], self.all_id)
            elif kind == "page":
                made = self.sim.api(token, "POST", "/pages", {"parent": {"page_id": self.tree.ids[parent]},
                                                             "properties": {"title": title_prop(title)},
                                                             "children": [paragraph(f"Body of {title}.")]})
                self.tree.ids[key] = made["id"]
            elif kind == "database":
                made = self.sim.api(token, "POST", "/databases", {
                    "parent": {"type": "page_id", "page_id": self.tree.ids[parent]},
                    "title": [{"type": "text", "text": {"content": title}}],
                    "initial_data_source": {"properties": {"Name": {"title": {}}}}})
                self.tree.ids[key] = made["id"]
                self.tree.data_sources[f"{key}_ds"] = made["data_sources"][0]["id"]
            else:  # a database row
                made = self.sim.api(token, "POST", "/pages", {
                    "parent": {"data_source_id": self.tree.data_sources[f"{parent}_ds"]},
                    "properties": {"Name": title_prop(title)}, "children": [paragraph(f"Row {title}.")]})
                self.tree.ids[key] = made["id"]
        for i in range(extra_pages):
            made = self.sim.api(self.all_token, "POST", "/pages", {
                "parent": {"page_id": self.tree["open"]},
                "properties": {"title": title_prop(f"NSIM {self.run} bulk {i:03d} ✓ עברית")}})
            self.tree.ids[f"bulk{i}"] = made["id"]
        acc = self.sim.set_access
        acc(self.tree["closed"], restricted=True, grant=[email_of("owner"), email_of("closed")])
        acc(self.tree["private_ts"], restricted=True, grant=[email_of("owner")])
        acc(self.tree["published"], public=True)
        acc(self.tree["private_page"], restricted=True, grant=[email_of("private")])
        acc(self.tree["guest1_page"], grant=[email_of("guest1")])
        acc(self.tree["guest2_page"], grant=[email_of("guest2")])
        acc(self.tree["row2"], restricted=True, grant=[email_of("rows")])
        self.it_id = self.sim.integration(f"Nsim it {self.run}", self.it_token,
                                          [self.tree[k] for k in SHARED_ROOTS])
        logger.info("Built tree %s: %d pages and databases", self.run, len(self.tree.ids))
        return self.tree

    def write(self, method: str, path: str, body: object = None) -> Any:
        """Notion's API with the token that sees the whole tree."""
        return self.sim.api(self.all_token, method, path, body)

    def add_page(self, key: str, parent: str, title: str) -> str:
        made = self.write("POST", "/pages", {"parent": {"page_id": self.tree[parent]},
                                             "properties": {"title": title_prop(f"NSIM {self.run} {title}")},
                                             "children": [paragraph(title)]})
        self.tree.ids[key] = made["id"]
        return made["id"]

    def add_row(self, key: str, database: str, title: str) -> str:
        made = self.write("POST", "/pages", {"parent": {"data_source_id": self.tree.data_sources[f"{database}_ds"]},
                                             "properties": {"Name": title_prop(f"NSIM {self.run} {title}")}})
        self.tree.ids[key] = made["id"]
        return made["id"]

    def rename(self, key: str, title: str) -> None:
        self.write("PATCH", f"/pages/{self.tree[key]}", {"properties": {"title": title_prop(f"NSIM {self.run} {title}")}})

    def append(self, key: str, text: str) -> None:
        self.write("PATCH", f"/blocks/{self.tree[key]}/children", {"children": [paragraph(text)]})

    def move(self, key: str, parent: str) -> None:
        self.write("POST", f"/pages/{self.tree[key]}/move", {"parent": {"page_id": self.tree[parent]}})

    def trash(self, key: str, trashed: bool = True) -> None:
        self.write("PATCH", f"/pages/{self.tree[key]}", {"in_trash": trashed})

    # ---- the connector ---------------------------------------------------------------------------------------

    async def start(self, *, mode: str = "workspace", indexing: dict[str, Any] | None = None) -> str | None:
        """A team connector over the ``it`` integration, in ``mode``; enabled, first sync awaited."""
        self.mode = mode
        if mode == "per_user":
            self._restrict_others()
        config: dict[str, Any] = {"auth": {"authType": "API_TOKEN", "apiToken": self.it_token},
                                  "filters": {"indexing": indexing or MANUAL_INDEXING}}
        if mode == "per_user":
            config["sync"] = {"accessMode": "per_user"}
        instance = _patient(lambda: self.client.create_connector(
            connector_type="Notion", instance_name=f"notion-sim-{self.run}", scope="team", config=config,
            auth_type="API_TOKEN"))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def connect(self, *keys: str) -> None:
        """Each person connects their own Notion account (a personal access token) to the per-user connector."""
        for key in keys:
            token = self.sim.pat(email_of(key))
            user = self.people[email_of(key)]
            resp = _patient(lambda user=user, token=token: requests.post(
                f"{user.base_url}/api/v1/connectors/{self.connector_id}/user-access", headers=user.headers,
                json={"token": token}, timeout=user.timeout))
            assert resp.status_code == 200, f"{key} could not connect: HTTP {resp.status_code} {resp.text[:300]}"
            self.connected[email_of(key)] = token

    def revoke(self, key: str) -> None:
        """Revoke the personal token a person connected with, in Notion."""
        self.sim.revoke_pat(self.connected.pop(email_of(key)))

    def _restrict_others(self) -> None:
        """Every other workspace-level page and database: nobody reads it while this test runs (module docstring)."""
        probe = f"nsim-probe@{DOMAIN}"
        self.sim.member(probe, "Nsim probe")
        token = self.sim.pat(probe)
        mine = set(self.tree.ids.values())
        top: set[str] = set()
        cursor = None
        while True:
            body: dict[str, Any] = {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}
            page = self.sim.api(token, "POST", "/search", body)
            for obj in page["results"]:
                parent = obj.get("parent") or {}
                if obj["object"] == "page" and parent.get("type") == "workspace":
                    top.add(obj["id"])
                elif obj["object"] == "data_source" and (obj.get("database_parent") or {}).get("type") == "workspace":
                    top.add(parent.get("database_id"))
            if not page.get("has_more"):
                break
            cursor = page["next_cursor"]
        self.sim.revoke_pat(token)
        self.sim.member(probe, "Nsim probe", active=False)
        self.restricted_others = sorted(i for i in top - mine if i)
        for node_id in self.restricted_others:
            self.sim.set_access(node_id, restricted=True)
        logger.info("Restricted %d other workspace-level pages and databases for this test",
                    len(self.restricted_others))

    def remove(self) -> None:
        for node_id in self.restricted_others:
            try:
                self.sim.set_access(node_id, restricted=False)
            except (requests.RequestException, RuntimeError):
                logger.exception("Could not lift the restriction on %s", node_id)
        self.restricted_others = []
        try:
            self.sim.clear_faults()
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear this suite's faults")
        if self.connector_id and os.getenv("NOTION_SIM_KEEP_CONNECTOR") != "1":
            for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                           lambda: self.client.delete_connector(self.connector_id)):
                try:
                    _patient(action)
                except (PipeshubClientError, requests.RequestException):
                    logger.exception("Teardown of connector %s failed", self.connector_id)
        for key in self.tree.ids:
            if key in {k for k, p, _ in LAYOUT if p is None}:
                try:
                    self.sim.api(self.all_token, "PATCH", f"/pages/{self.tree[key]}", {"in_trash": True},
                                 ok=(200, 400, 404))
                except Exception:
                    logger.exception("Could not trash root %s", key)
        # Out of the workspace again: another connector over this simulator must not list them.
        for key, (role, _) in PEOPLE.items():
            if role != "none":
                try:
                    self.sim.member(email_of(key), f"Nsim {key}", active=False)
                except (requests.RequestException, RuntimeError):
                    logger.exception("Could not remove %s from the workspace", key)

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
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        """Live records of the connector, placeholders left out."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, ext: r.externalRecordId, "
                "type: r.recordType, name: r.recordName, deleted: r.isDeleted, placeholder: r.isPlaceholder, "
                "indexing: r.indexingStatus}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS ext, r.recordType AS "
                "type, r.recordName AS name, r.isDeleted AS deleted, r.isPlaceholder AS placeholder, "
                "r.indexingStatus AS indexing", params)
        return [r for r in rows or [] if not r.get("deleted") and not r.get("placeholder")]

    # ---- the comparison --------------------------------------------------------------------------------------

    def model(self) -> tuple[set[str], dict[str, set[str]]]:
        """The ids the connector must hold, and per id who (PipesHub e-mail, lower) the mode lets read it."""
        people = self.sim.people()
        if self.mode == "workspace":
            want = self.sim.expected(self.it_id)
            ids = {p["id"] for p in want["pages"]} | {d["id"] for d in want["data_sources"]}
            members = {e for e, p in people.items() if not p["guest"]}
            readers = {e for e in self.people if self._notion_email(e) in members}
            return ids, {i: set(readers) for i in ids}
        notion = self.sim.readers(self.all_id)
        connected = {e for e in self.connected if self._notion_email(e) in people
                     and not people[self._notion_email(e)]["guest"]}
        view = {i: {e for e in connected if self._notion_email(e) in r} for i, r in notion.items()}
        return {i for i, r in view.items() if r}, view

    @staticmethod
    def _notion_email(email: str) -> str:
        return email.lower()

    async def _open_all(self, records: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        def status(user: Any, record_id: str) -> int:
            return _patient(lambda: requests.get(f"{user.base_url}/api/v1/knowledgeBase/record/{record_id}",
                                                 headers=user.headers, timeout=user.timeout)).status_code

        async def one(email: str, user: Any, rid: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (email, rid), await asyncio.to_thread(status, user, rid)

        return dict(await asyncio.gather(*(one(e, u, r["id"]) for r in records for e, u in self.people.items())))

    async def differences(self) -> tuple[list[dict[str, Any]], dict[str, tuple[int, int]]]:
        """The problems, and per person (PipesHub opens, the model's count)."""
        ids, readers = self.model()
        mine = set(self.tree.ids.values()) | set(self.tree.data_sources.values())
        records = [r for r in await self.records() if r["type"] in ("WEBPAGE", "DATASOURCE")]
        problems: list[dict[str, Any]] = []
        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[str(r["ext"])].append(r)
        problems += [{"type": "MISSING", "id": i} for i in sorted(ids - set(by_ext))]
        problems += [{"type": "DUPLICATE", "id": e, "item": rs[0]["name"]} for e, rs in by_ext.items() if len(rs) > 1]
        opened = await self._open_all(records)
        counts: dict[str, list[int]] = {e: [0, sum(1 for i in ids if e in readers.get(i, ()))] for e in self.people}
        for r in records:
            ext = str(r["ext"])
            may = readers.get(ext, set()) if ext in ids else set()
            for email in self.people:
                code = opened[(email, r["id"])]
                if code != 200 and code not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": email, "item": r["name"], "status": code})
                    continue
                if code == 200:
                    counts[email][0] += 1
                if ext not in ids:
                    if code == 200:
                        problems.append({"type": "STALE", "user": email, "item": r["name"], "foreign": ext not in mine})
                elif code == 200 and email not in may:
                    problems.append({"type": "LEAK", "user": email, "item": r["name"]})
                elif code != 200 and email in may:
                    problems.append({"type": "DENIED", "user": email, "item": r["name"], "status": code})
        return problems, {e: (c[0], c[1]) for e, c in counts.items()}

    async def assert_matches(self, label: str) -> dict[str, tuple[int, int]]:
        """Every probed person opens exactly what the mode's model lets them read; nothing missing, stale or
        stored twice. Returns per person (opened in PipesHub, the model's count)."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems, counts = await self.differences()
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s [%s mode]: per person (PipesHub, model): %s", label, self.mode,
                    json.dumps({e.split("@")[0]: c for e, c in counts.items()}))
        assert not problems, (
            f"{label}: PipesHub differs from the {self.mode} model in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}")
        return counts

    def notion_gap(self) -> dict[str, int]:
        """Workspace mode against Notion's own readers: per kind of difference, how many (person, record) pairs.
        The mode's documented limit, so reported, not failed: members read what Notion restricts (OVER), guests
        and anyone outside ``/v1/users`` read nothing (UNDER)."""
        ids, model = self.model()
        notion = self.sim.readers(self.it_id)
        gap: Counter = Counter()
        for i in ids:
            for email in self.people:
                in_model, in_notion = email in model.get(i, ()), email in notion.get(i, set())
                if in_model and not in_notion:
                    gap["OVER"] += 1
                elif in_notion and not in_model:
                    gap["UNDER"] += 1
        return dict(gap)


# ---- fixtures --------------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def notion_sim() -> NotionSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Notion simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = NotionSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    if sim.http.get(f"{sim.base_url}/_sim/notion/access", timeout=60).status_code == 404:
        pytest.skip("the simulator at this commit has no access model (/_sim/notion/access, /members, /pats): "
                    "the notion_sim suite needs a newer CONNSIM_REF")
    return sim


class _Admin:
    """The connector's creator, through the admin client (its token refreshes)."""

    def __init__(self, client: PipeshubClient) -> None:
        self.client = client
        self.base_url = client.base_url
        self.timeout = client.timeout_seconds

    @property
    def headers(self) -> dict[str, str]:
        return self.client._headers()


def _login_existing(client: PipeshubClient, email: str, password: str) -> SecondUser | None:
    for attempt in range(8):
        try:
            token = local_auth.log_in(client.base_url, email, password, client.timeout_seconds)
            break
        except (requests.HTTPError, RuntimeError) as exc:
            if "429" not in str(exc) or attempt == 7:
                return None
            time.sleep(15 * (attempt + 1))  # the shared stack's login rate limit
    graph_user = _wait_for_graph_user(client, email)
    return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                      email=email, token=token, base_url=client.base_url, timeout=client.timeout_seconds)


@pytest.fixture(scope="session")
def notion_sim_people(notion_sim: NotionSim, pipeshub_client: PipeshubClient) -> dict[str, Any]:
    """The probed people by PipesHub e-mail (lower): an account for every PEOPLE entry that has one (kept after the
    session, as the other simulator suites do: a deleted e-mail cannot join the org again), the creator, and the
    existing accounts named in ``NOTION_SIM_EXTRA_USERS`` (members of the simulated workspace with a password in
    ``NOTION_SIM_EXTRA_PASSWORD``; probed only, never written to)."""
    pipeshub_client._ensure_access_token()
    people: dict[str, Any] = {"creator": _Admin(pipeshub_client)}
    for key, (_, has_account) in PEOPLE.items():
        if not has_account:
            continue
        email = email_of(key)
        user = _login_existing(pipeshub_client, email, TEST_USER_PASSWORD)
        if user is None:
            try:
                user = source_user_account(pipeshub_client, email, f"Nsim {key}")
            except RuntimeError:
                # A new account's password can be refused for a few seconds after it is written.
                for _ in range(6):
                    time.sleep(5)
                    user = _login_existing(pipeshub_client, email, TEST_USER_PASSWORD)
                    if user is not None:
                        break
        assert user is not None, f"no PipesHub account to probe {email} with"
        people[email.lower()] = user
    extra_password = os.getenv("NOTION_SIM_EXTRA_PASSWORD", "")
    for email in filter(None, (e.strip().lower() for e in os.getenv("NOTION_SIM_EXTRA_USERS", "").split(","))):
        user = _login_existing(pipeshub_client, email, extra_password) if extra_password else None
        if user is not None:
            people[email] = user
    logger.info("Probing %d people", len(people))
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def notion_sim_world(notion_sim: NotionSim, notion_sim_people: dict[str, Any], pipeshub_client: PipeshubClient,
                           graph_provider: Any):
    world = NotionSimWorld(notion_sim, pipeshub_client, graph_provider, notion_sim_people)
    try:
        yield world
    finally:
        world.remove()
