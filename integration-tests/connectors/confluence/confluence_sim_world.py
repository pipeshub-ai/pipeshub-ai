# pyright: ignore-file

"""A Confluence Cloud site the test owns, and who may read what (the confluence_sim suite).

The simulator is the one of docker-compose.integration.confluence-sim.yml. Each module run builds three
spaces through the vendor API, gives named people named kinds of access, syncs, changes the site and syncs
again. After a sync every probed person (a PipesHub account with the person's e-mail) opens every record of
the connector (``GET /api/v1/knowledgeBase/record/:id``, the check search and chat use) and the result is
compared with the simulator's per-person oracle (``/_sim/confluence/access``):

  LEAK       a person opens a record Confluence does not let them read
  DENIED     a person can read an item in Confluence but PipesHub refuses the record
  MISSING    an item that should be synced has no record
  STALE      a record of an item that is gone, or left out by a filter, is still there
  DUPLICATE  two live records for one item
  UNSETTLED  opening a record answered neither 200 nor a refusal
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter
from collections.abc import AsyncGenerator, Callable
from typing import Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus

from connectors.confluence import confluence_sim as sim
from connectors.sharepoint.sim_world import _account
from helper.local_auth import log_in
from helper.record_access import record_access_status
from helper.second_user import NO_ACCESS_STATUSES, SecondUser
from helper.source_credentials import source_unavailable

logger = logging.getLogger("confluence-sim-world")

URL_ENV = "CONFLUENCE_SIM_URL"
CONNECTOR_URL = os.getenv("CONFLUENCE_SIM_CONNECTOR_URL", "http://confluence-access.atlassian.net")
SYNC_ACCOUNT = "svc-pipeshub-sync@simcorp.example.com"
OUTSIDER = "it-confluence-outsider@simcorp.example.com"
PINNED = ("pinned.one@simcorp.example.com", "pinned.two@simcorp.example.com")
SYNC_TIMEOUT_SEC = int(os.getenv("CONFLUENCE_SIM_SYNC_TIMEOUT_SEC", "600"))
SETTLE_TIMEOUT_SEC = int(os.getenv("CONFLUENCE_SIM_SETTLE_TIMEOUT_SEC", "90"))
RUNNING = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}

# The kinds of access the tests need; each role is one member of the site, picked in the order of /_sim/users.
ROLES = (
    "group_a", "group_b", "group_removed", "direct", "direct_revoked", "restricted_user", "restricted_group",
    "plain_one", "plain_two", "no_product", "disabled_before", "disabled_group", "disabled_direct",
    "disabled_restricted", "lost_access", "offboarded", "deleted", "joiner",
)

_RECORDS = (
    "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS ext, r.recordName AS name, "
    "r.recordType AS type, r.indexingStatus AS indexing, r.externalParentId AS parent, "
    "r.externalGroupId AS space, r.version AS version, r.isDeleted AS deleted, r.isPlaceholder AS placeholder"
)
_RECORDS_AQL = (
    "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, ext: r.externalRecordId, name: r.recordName, "
    "type: r.recordType, indexing: r.indexingStatus, parent: r.externalParentId, space: r.externalGroupId, "
    "version: r.version, deleted: r.isDeleted, placeholder: r.isPlaceholder}"
)

MANUAL = {"operator": "is", "type": "boolean", "value": True}


def list_filter(operator: str, values: list[str]) -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": list(values)}


def date_filter(*, after: int | None = None, before: int | None = None) -> dict[str, Any]:
    return {"type": "datetime", "operator": "is_before" if after is None else "is_after",
            "value": {"start": after, "end": before}}


def off(*keys: str) -> dict[str, Any]:
    return {k: {"operator": "is", "type": "boolean", "value": False} for k in keys}


def patient(call: Callable[[], Any]) -> Any:
    """Retry a PipesHub call the shared stack turned away (429/502/503)."""
    for _ in range(20):
        try:
            return call()
        except Exception as e:
            if not any(code in str(e) for code in ("429", "502", "503")):
                raise
            time.sleep(6)
    return call()


def deactivate(account_id: str, verb: str = "disable") -> None:
    """The organization admin API: disable, enable or delete an account."""
    sim.ok("POST", f"/users/{account_id}/manage/lifecycle/{verb}")


def grant(space_key: str, *, user: str | None = None, group: str | None = None,
          operation: str = "read", target: str = "space") -> str:
    return str(sim.ok("POST", f"/wiki/rest/api/space/{space_key}/permission", {
        "subject": {"type": "user" if user else "group", "identifier": user or group},
        "operation": {"key": operation, "target": target}})["id"])


def revoke(space_key: str, permission_id: str) -> None:
    sim.ok("DELETE", f"/wiki/rest/api/space/{space_key}/permission/{permission_id}")


def group_id(name: str) -> str:
    return next(g["id"] for g in sim.ok("GET", "/wiki/rest/api/group?limit=200")["results"] if g["name"] == name)


def add_member(group: str, account_id: str) -> None:
    sim.ok("POST", f"/wiki/rest/api/group/userByGroupId?groupId={group}", {"accountId": account_id})


def remove_member(group: str, account_id: str) -> None:
    sim.ok("DELETE", f"/wiki/rest/api/group/userByGroupId?groupId={group}&accountId={account_id}")


def groups_of(account_id: str) -> list[str]:
    return [g["id"] for g in sim.ok("GET", f"/wiki/rest/api/user/memberof?accountId={account_id}&limit=200")["results"]]


def blogpost(space_id: str, title: str, text: str) -> str:
    return str(sim.ok("POST", "/wiki/api/v2/blogposts", {
        "spaceId": space_id, "status": "current", "title": title, "body": sim.storage(text)})["id"])


class ConfluenceSite:
    """Three spaces and the people the tests give access in them.

    O is open to every licensed user (confluence-users), G only to ``group_a``'s group, D only to people
    named on it. Items are known by short keys; ``ids`` holds their Confluence ids.
    """

    def __init__(self) -> None:
        self.tag = uuid.uuid4().hex[:6].upper()
        self.keys = {k: f"CS{k}{self.tag}" for k in "OGD"}
        self.spaces: dict[str, dict[str, Any]] = {}
        self.ids: dict[str, str] = {}
        self.space_of: dict[str, str] = {}
        self.gone: set[str] = set()
        self.people: dict[str, dict[str, Any]] = {}
        self.emails: dict[str, str] = {}
        self.permission: dict[str, str] = {}
        self.groups: dict[str, str] = {}

    def title(self, key: str) -> str:
        return f"IT {key} {self.tag}"

    def add(self, key: str, space: str, content_id: str) -> str:
        self.ids[key], self.space_of[key] = content_id, space
        return content_id

    def page(self, key: str, space: str, parent: str | None = None, text: str | None = None,
             title: str | None = None) -> str:
        return self.add(key, space, sim.create_page(
            str(self.spaces[space]["id"]), title or self.title(key), text or f"{key} of {self.tag}",
            self.ids[parent] if parent else None))

    def attach(self, key: str, page: str, name: str | None = None) -> str:
        return self.add(key, self.space_of[page], sim.upload(
            self.ids[page], name or f"{key}-{self.tag}.txt", f"{key} of {self.tag}".encode(), "text/plain"))

    def space_permission(self, space: str, principal_id: str) -> list[str]:
        rows = sim.ok("GET", f"/wiki/api/v2/spaces/{self.spaces[space]['id']}/permissions?limit=250")["results"]
        return [str(r["id"]) for r in rows
                if r["principal"]["id"] == principal_id and r["operation"]["key"] == "read"]

    def build(self) -> None:
        directory = sim.ok("GET", "/_sim/users?detail=true")
        members = [p for p in directory if p["active"] and p["email"] and p["email"] not in PINNED
                   and p["team"] != "Guests" and p["account_type"] == "atlassian"]
        assert len(members) >= len(ROLES), f"the site has too few members for the roles: {len(members)}"
        self.people = dict(zip(ROLES, members))
        by_email = {p["email"]: p for p in directory if p["email"]}
        self.people["pinned_one"], self.people["pinned_two"] = (by_email[e] for e in PINNED)
        self.people["guest"] = next(p for p in directory if p["team"] == "Guests")
        self.people["inactive_in_site"] = next(p for p in directory if not p["active"] and p["email"])
        acc = {role: p["account_id"] for role, p in self.people.items()}
        users = group_id("confluence-users")
        self.groups["users"] = users

        for which, key in self.keys.items():
            self.spaces[which] = sim.create_space(key, f"IT access {which} {self.tag}")
            self.add(f"home_{which}", which, str(self.spaces[which]["homepageId"]))

        self.groups["a"] = sim.create_group(f"it-cs-a-{self.tag.lower()}", [
            acc[r] for r in ("group_a", "group_b", "group_removed", "disabled_before", "disabled_group",
                             "offboarded", "deleted")])
        self.groups["r"] = sim.create_group(f"it-cs-r-{self.tag.lower()}", [acc["restricted_group"]])
        for which in "GD":
            for pid in self.space_permission(which, users):
                revoke(self.keys[which], pid)
        self.permission["a_on_G"] = grant(self.keys["G"], group=self.groups["a"])
        for role in ("direct", "direct_revoked", "disabled_direct", "offboarded", "deleted", "lost_access",
                     "pinned_one"):
            self.permission[role] = grant(self.keys["D"], user=acc[role])

        self.page("open", "O")
        self.page("open_child", "O", parent="open")
        self.page("restricted", "O")
        self.page("restricted_child", "O", parent="restricted")
        self.page("group_restricted", "O")
        self.page("movable", "O")
        self.page("unicode", "O", title=f"Überblick 概要 \U0001f680 {'long ' * 30}{self.tag}",
                  text="naïve café — Ω " + "word " * 4000)
        self.add("folder", "O", sim.create_folder(str(self.spaces["O"]["id"]), self.title("folder")))
        self.page("in_folder", "O", parent="folder")
        self.add("blog", "O", blogpost(str(self.spaces["O"]["id"]), self.title("blog"), "blog of the open space"))
        self.attach("att_open", "open")
        self.attach("att_restricted", "restricted")
        sim.footer_comment(f"comment on open {self.tag}", page_id=self.ids["open"])
        sim.footer_comment(f"comment on restricted {self.tag}", page_id=self.ids["restricted"])
        self.page("g_page", "G")
        self.page("g_child", "G", parent="g_page")
        self.attach("att_g", "g_page")
        self.page("d_page", "D")
        self.add("d_blog", "D", blogpost(str(self.spaces["D"]["id"]), self.title("d_blog"), "blog of D"))

        me = sim.current_account_id()
        sim.restrict(self.ids["restricted"], users=[me, acc["restricted_user"], acc["disabled_restricted"]])
        sim.restrict(self.ids["group_restricted"], users=[me], groups=[self.groups["r"]])
        # Before the first sync: one member without any product access, one account already disabled.
        for gid in groups_of(acc["no_product"]):
            remove_member(gid, acc["no_product"])
        deactivate(acc["disabled_before"])

    def scope(self, spaces: str = "OGD") -> set[str]:
        return {self.ids[k] for k, s in self.space_of.items() if s in spaces and k not in self.gone}


class ConfluenceSimWorld:
    """One connector on the site, and the comparison between them."""

    def __init__(self, site: ConfluenceSite, client: Any, graph: Any, accounts: dict[str, SecondUser]) -> None:
        self.site = site
        self.client = client
        self.graph = graph
        self.accounts = accounts
        self.connector_id: str | None = None
        self.spaces = "OGD"
        # Keys of the items the filters leave in; None: everything in ``spaces``.
        self.only: set[str] | None = None

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _filters(self, sync: dict[str, Any] | None, indexing: dict[str, Any] | None) -> dict[str, Any]:
        values = {"space_keys": list_filter("in", list(self.site.keys.values())), **(sync or {})}
        return {"sync": {"values": values},
                "indexing": {"values": indexing if indexing is not None else {"enable_manual_sync": MANUAL}}}

    async def start(self, *, sync: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None) -> None:
        instance = patient(lambda: self.client.create_connector(
            connector_type="Confluence", instance_name=f"confluence-access-sim-{uuid.uuid4().hex[:8]}",
            scope="team", auth_type="API_TOKEN",
            config={"auth": {"authType": "API_TOKEN", "baseUrl": CONNECTOR_URL, "email": SYNC_ACCOUNT,
                             "apiToken": "sim-token"}, "filters": self._filters(sync, indexing)}))
        self.connector_id = instance.connector_id
        assert self.connector_id, "Connector must have a valid ID"
        await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def _doc(self) -> dict[str, Any]:
        return patient(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._doc().get("status") in RUNNING:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(3)

    async def _run(self, trigger: Callable[[], Any]) -> str | None:
        """Trigger a run, wait for the product to record its end, return the outcome it recorded."""
        await self._wait_idle()
        before = self._doc().get("lastSyncFinishedAtTimestamp") or 0
        patient(trigger)
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._doc()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            assert time.monotonic() < deadline, f"no sync of {self.connector_id} ended: {doc.get('status')}"
            await asyncio.sleep(3)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def set_filters(self, *, sync: dict[str, Any] | None = None,
                          indexing: dict[str, Any] | None = None) -> str | None:
        """New filters (the connector must be off to take them), then the sync that turning it on starts."""
        await self._wait_idle()
        patient(lambda: self.client.toggle_sync(self.connector_id, enable=False))
        filters = self._filters(sync, indexing)
        patient(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove(self) -> None:
        sim.ok("DELETE", "/_sim/faults")
        if not self.connector_id or os.getenv("CONFLUENCE_SIM_KEEP_CONNECTOR") == "1":
            return
        try:
            patient(lambda: self.client.toggle_sync(self.connector_id, enable=False))
            patient(lambda: self.client.delete_connector(self.connector_id))
        except Exception:
            logger.exception("Teardown of connector %s failed", self.connector_id)

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(_RECORDS_AQL, bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(_RECORDS, params)
        return [r for r in rows or [] if not r["deleted"] and not r["placeholder"]]

    async def by_ext(self) -> dict[str, dict[str, Any]]:
        return {r["ext"]: r for r in await self.records()}

    # ---- the comparison -------------------------------------------------------------------------------

    def readable(self, role: str) -> set[str]:
        """What Confluence lets the person read (ids); the outsider is not on the site."""
        person = self.site.people.get(role)
        # The org admin created the connector and is not on the site, so PipesHub links them to the account the
        # connector signs in with: they reach what it reaches.
        if role in ("sync_account", "org_admin"):
            query = f"email={SYNC_ACCOUNT}"
        elif person is None:
            return set()
        else:
            query = f"account_id={person['account_id']}"
        seen = sim.ok("GET", f"/_sim/confluence/access?{query}&ids=true")
        return {i for k in ("page_ids", "blogpost_ids", "folder_ids", "attachment_ids") for i in seen.get(k, [])}

    def in_scope(self) -> set[str]:
        ids = self.site.scope(self.spaces)
        return ids if self.only is None else ids & {self.site.ids[k] for k in self.only}

    async def _open_all(self, records: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(6)

        async def one(role: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                for _ in range(20):
                    status = await asyncio.to_thread(record_access_status, user, record_id)
                    if status not in (429, 502, 503):
                        break
                    await asyncio.sleep(5)
                return (role, record_id), status

        return dict(await asyncio.gather(*(one(role, user, r["id"])
                                           for r in records for role, user in self.accounts.items())))

    async def differences(self) -> list[dict[str, Any]]:
        records = await self.records()
        wanted = self.in_scope()
        known = set(self.site.ids.values())
        problems: list[dict[str, Any]] = []
        held = Counter(r["ext"] for r in records)
        problems += [{"type": "DUPLICATE", "ext": e} for e, n in held.items() if n > 1]
        visible_to_sync = self.readable("sync_account")
        names = {v: k for k, v in self.site.ids.items()}
        problems += [{"type": "MISSING", "item": names[i]} for i in wanted & visible_to_sync if i not in held]
        compared = [r for r in records if r["ext"] in known]
        problems += [{"type": "STALE", "item": names[r["ext"]], "detail": "record of an item gone or filtered out"}
                     for r in compared if r["ext"] not in wanted]
        oracle = {role: self.readable(role) for role in self.accounts}
        opened = await self._open_all(compared)
        for record in compared:
            ext = record["ext"]
            for role in self.accounts:
                status = opened[(role, record["id"])]
                should = ext in oracle[role] and ext in wanted
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "who": role, "item": names[ext], "status": status})
                elif status == 200 and not should:
                    problems.append({"type": "LEAK", "who": role, "item": names[ext]})
                elif status != 200 and should:
                    problems.append({"type": "DENIED", "who": role, "item": names[ext]})
        return problems

    async def assert_matches_source(self, label: str, *, allow: Callable[[dict[str, Any]], bool] | None = None) -> None:
        """Retries for a while: graph writes land shortly after a sync ends. ``allow`` marks a known bug's
        differences, which are left for the test that holds the bug."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = [p for p in await self.differences() if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(10)
        assert not problems, (f"{label}: PipesHub differs from Confluence in {len(problems)} way(s) "
                              f"({dict(Counter(p['type'] for p in problems))}): {problems[:40]}")


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def confluence_sim_url() -> Any:
    """Point the shared Confluence simulator helpers (confluence_sim.py) at this suite's own simulator."""
    url = os.getenv(URL_ENV, "").strip().rstrip("/")
    if not url:
        source_unavailable("The Confluence simulator of the confluence_sim suite is not configured.",
                           secrets=[URL_ENV])
    try:
        requests.get(f"{url}/_sim/health", timeout=10).raise_for_status()
    except requests.RequestException as exc:
        pytest.fail(f"{URL_ENV}={url} is set but the simulator does not answer: {exc}")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sim, "sim_origin", lambda: url)
        patch.setattr(sim, "_auth", lambda: (SYNC_ACCOUNT, "sim-token"))
        sim.ok("POST", "/_sim/reset")
        sim.ok("DELETE", "/_sim/faults")
        yield url
        sim.ok("DELETE", "/_sim/faults")
        sim.ok("POST", "/_sim/reset")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def confluence_site_world(
    confluence_sim_url: str, pipeshub_client: Any, graph_provider: Any,
) -> AsyncGenerator[ConfluenceSimWorld, None]:
    """A freshly built site and a connector that has not synced yet; one per module."""
    site = ConfluenceSite()
    site.build()
    pipeshub_client._ensure_access_token()
    accounts = {role: patient(lambda p=person: _account(pipeshub_client, p["email"], f"Confluence sim {p['email']}"))
                for role, person in site.people.items()}
    accounts["sync_account"] = patient(lambda: _account(pipeshub_client, SYNC_ACCOUNT, "Confluence sim sync"))
    accounts["outsider"] = patient(lambda: _account(pipeshub_client, OUTSIDER, "Confluence sim outsider"))
    admin_email = os.environ["PIPESHUB_TEST_USER_EMAIL"]
    accounts["org_admin"] = SecondUser(
        user_id="", graph_id="", email=admin_email, base_url=pipeshub_client.base_url,
        timeout=pipeshub_client.timeout_seconds,
        token=log_in(pipeshub_client.base_url, admin_email, os.environ["PIPESHUB_TEST_USER_PASSWORD"]))
    world = ConfluenceSimWorld(site, pipeshub_client, graph_provider, accounts)
    try:
        yield world
    finally:
        world.remove()
