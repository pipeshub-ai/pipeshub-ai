# pyright: ignore-file

"""Google Drive (Workspace) against the connectors-simulator: the simulated account, its connector, and who may
open what.

The simulator (``connsim serve google``) answers Drive v3, the Admin Directory and Google's token endpoint over a
generated Workspace: two verified domains, groups (nested too), My Drives, shared drives with members-only and
domain-only restrictions, user, group, domain and "anyone" shares (discoverable or by link only), limited-access
folders, trashed items, suspended people and outside owners. The connector calls Google's fixed host names over
HTTPS; the stack routes them to the simulator (``docker-compose.integration.google-sim.yml``). This process drives
the simulator through its control API on the published port (``GOOGLE_SIM_URL``).

The oracle is the simulator's ``/_sim/google/access`` (Google's documented sharing rules), narrowed by two choices
the connector makes on purpose:

  * the trash: the connector drops the records of trashed items (Drive still lets their readers open them);
  * the connector's creator: PipesHub links them to the account the connector authenticates as (the Workspace
    administrator), so they see what that account sees;
  * its reach: it reads Drive as the people who have a PipesHub account (``_get_users_to_sync``), so an item none
    of them lists (one owned by someone without an account and reachable only through a domain or "anyone" share)
    is never seen. ``/_sim/google/listable`` says what each of them lists.

Each probed person is a PipesHub account with a Google address, logged in. The records the knowledge hub lists for
them, and the records they can open, must be exactly the oracle's. The differences:

  LEAK       a person sees a record Google does not let them open
  DENIED     a person may open an item in Google, PipesHub has its record, and refuses it
  MISSING    an item in the connector's reach has no live record
  STALE      a record of an item that is gone, trashed or outside the sync's scope still shows for someone
  DUPLICATE  two live records for one item
  UNSETTLED  opening a record answered neither 200 nor a refusal
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

from helper.config import TEST_USER_PASSWORD
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    _seed_password,
    _wait_for_graph_user,
)
from helper.source_credentials import source_unavailable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("google-drive-sim")

CONNECTOR_TYPE = "Drive Workspace"
SIM_URL_ENV = "GOOGLE_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("GOOGLE_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 10
# PipesHub's rate limit answers 429 on a busy stack: wait this long, this many times, before giving up.
RATE_WAIT_SEC = 15
RATE_RETRIES = 20
SETTLE_TIMEOUT_SEC = int(os.getenv("GOOGLE_SIM_SETTLE_TIMEOUT_SEC", "120"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
# Per person, how many records outside their oracle are opened to check they are refused.
REFUSE_SAMPLE = 25
# How many people of the account get a PipesHub account and are probed, beyond the special cases.
PEOPLE = int(os.getenv("GOOGLE_SIM_PEOPLE", "12"))
# Logins for accounts that already exist (a shared stack): never reseeded, so tried as they are.
EXISTING_PASSWORD_ENVS = ("GOOGLE_SIM_EXISTING_PASSWORD", "GOOGLE_SIM_EXISTING_PASSWORD_2")
# New PipesHub accounts are made only for addresses on these reserved domains, so no test mails a real person.
SAFE_SUFFIXES = (".example.com", ".example")
DRIVE_ROOT_PREFIX = "0A"  # My Drive roots and shared drive ids: containers, not items of the oracle
FOLDER = "application/vnd.google-apps.folder"


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def _get(url: str, **kwargs: Any) -> requests.Response:
    """requests.get, waiting out PipesHub's rate limit and a busy stack's passing 502/503s."""
    for _ in range(RATE_RETRIES):
        resp = requests.get(url, **kwargs)
        if resp.status_code not in (429, 502, 503):
            return resp
        time.sleep(RATE_WAIT_SEC)
    return resp


class _Patient:
    """The PipesHub client, waiting out its rate limit on every call."""

    def __init__(self, client: PipeshubClient) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            for attempt in range(RATE_RETRIES):
                try:
                    return attr(*args, **kwargs)
                except PipeshubClientError as exc:
                    if "429" not in str(exc) or attempt == RATE_RETRIES - 1:
                        raise
                    time.sleep(RATE_WAIT_SEC)
            return None

        return call


def _open_status(user: SecondUser, record_id: str) -> int:
    """HTTP status of opening the record as ``user`` (200: they can), past the rate limit."""
    return _get(f"{user.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=user.headers,
                timeout=user.timeout).status_code


def pipeshub_accounts(client: PipeshubClient) -> set[str]:
    """Every account address of the org (the users list is paged)."""
    out, page = set(), 1
    while True:
        resp = _get(f"{client.base_url}/api/v1/users", headers=client._headers(),
                            params={"page": page, "limit": 100}, timeout=client.timeout_seconds)
        resp.raise_for_status()
        body = resp.json()
        out |= {str(u.get("email") or "").lower() for u in body.get("users") or []}
        if not (body.get("pagination") or {}).get("hasNextPage"):
            return out
        page += 1


def status_fault(path_regex: str, code: int, *, method: str | None = "GET", **trigger: float) -> dict[str, Any]:
    """A simulator fault rule: matching requests answer ``code`` in Google's error body."""
    rule: dict[str, Any] = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def service_account_json() -> str:
    """A key file shaped like Google's, with a key made for this run (the simulator does not check signatures)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    project = "connsim-drive-it"
    return json.dumps({
        "type": "service_account", "project_id": project, "private_key_id": uuid.uuid4().hex, "private_key": pem,
        "client_email": f"pipeshub-drive-it@{project}.iam.gserviceaccount.com", "client_id": str(uuid.uuid4().int)[:21],
        "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",
        "universe_domain": "googleapis.com",
    })


class GoogleSim:
    """The simulator's control API (``/_sim/...``, never faulted) and, as any person, its Drive API."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()
        self._fault_rules: list[dict[str, Any]] = []

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def reset(self) -> None:
        self.call("DELETE", "/_sim/faults")
        self.call("POST", "/_sim/reset")

    def users(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/google/users")

    def externals(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/google/externals")

    def admin(self) -> str:
        return next(u["email"] for u in self.users() if u.get("is_admin") and u.get("active"))

    def access(self, person: str) -> tuple[set[str], set[str]]:
        """(every item the person may open, those of them in the trash)."""
        drive = self.call("GET", "/_sim/google/access", person=person, ids="true").get("drive") or {}
        return set(drive.get("ids") or []), set(drive.get("in_trash") or [])

    def explain(self, person: str, ids: Iterable[str]) -> dict[str, Any]:
        ids, out = sorted(ids), {}
        for k in range(0, len(ids), 50):
            out.update(self.call("GET", "/_sim/google/access", person=person,
                                 explain=",".join(ids[k:k + 50])).get("explain") or {})
        return out

    def listable(self, person: str) -> set[str]:
        return set(self.call("GET", "/_sim/google/listable", person=person).get("ids") or [])

    def sharers(self, ids: Iterable[str]) -> dict[str, list[str]]:
        ids, out = sorted(ids), {}
        for k in range(0, len(ids), 100):
            out.update(self.call("GET", "/_sim/google/sharers", ids=",".join(ids[k:k + 100])))
        return out

    def advance(self, *changes: dict[str, Any], counts: dict[str, int] | None = None) -> dict[str, list[dict]]:
        body: dict[str, Any] = {"changes": list(changes)}
        if counts:
            body["counts"] = counts
        return self.call("POST", "/_sim/google/clock/advance", body).get("changes") or {}

    def drive(self, person: str, path: str, **params: Any) -> dict[str, Any] | None:
        """A Drive v3 call as ``person`` (the simulator's ``sim:<address>`` bearer); None when it refuses."""
        resp = self.http.get(f"{self.base_url}/drive/v3/{path}", params=params,
                             headers={"Authorization": f"Bearer sim:{person}"}, timeout=self.timeout)
        return resp.json() if resp.ok else None

    def create_file(self, person: str, name: str, mime: str = "application/vnd.google-apps.document") -> str:
        """files.create as ``person``, in their My Drive; returns the new item's id."""
        resp = self.http.post(f"{self.base_url}/drive/v3/files", json={"name": name, "mimeType": mime},
                              headers={"Authorization": f"Bearer sim:{person}"}, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()["id"]

    def faults(self, *rules: dict[str, Any]) -> None:
        self.call("DELETE", "/_sim/faults")
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})
        self._fault_rules = list(rules)

    def clear_faults(self) -> int:
        """Remove the faults and return how many requests they answered; a test whose fault never fired proves
        nothing, so callers assert on it."""
        fired = len(self.call("GET", "/_sim/faults/log"))
        self._fault_rules = []
        self.call("DELETE", "/_sim/faults")
        return fired


@dataclass
class Scope:
    """What a sync's filters leave in: ``keep(meta)`` over an item's Drive metadata (None keeps everything)."""

    keep: Callable[[dict[str, Any]], bool] | None = None
    files_only: bool = False


@dataclass
class Difference:
    kind: str
    person: str
    item: str
    detail: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"{self.kind}({self.person}, {self.item}, {self.detail})"


class DriveWorld:
    """One test's connector over the simulated account, and the comparison between them."""

    def __init__(self, sim: GoogleSim, client: PipeshubClient, graph: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = _Patient(client)
        self.graph = graph
        self.people = people
        self.connector_id: str | None = None
        self._meta: dict[str, dict[str, Any]] = {}
        self.shown_ok: dict[str, set[str]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, *, filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    enable: bool = True) -> str | None:
        if reuse := os.getenv("GOOGLE_SIM_REUSE_CONNECTOR"):  # debugging: an existing connector (keep it too)
            self.connector_id = reuse
            return await self.sync()
        indexing = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": manual_indexing}}
        config = {"auth": {"adminEmail": self.sim.admin(), "serviceAccountJson": service_account_json()},
                  "filters": {"indexing": {"values": indexing}, **({"sync": {"values": filters}} if filters else {})}}
        instance = self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Drive Workspace (it-google-drive-workspace) {uuid.uuid4().hex[:6]}",
            scope="team", config=config, auth_type="CUSTOM")
        assert instance.connector_id, "the connector has an id"
        self.connector_id = instance.connector_id
        return await self.enable() if enable else None

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def set_filters(self, filters: dict[str, Any]) -> None:
        """New sync filters: the product takes them only while the connector is off; turning it on syncs."""
        await self._wait_idle()
        self.client.toggle_sync(self.connector_id, enable=False)
        self.client.update_connector_filters_sync_config(self.connector_id, filters={"sync": {"values": filters}})

    def remove_connector(self) -> None:
        if os.getenv("GOOGLE_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s for inspection", self.connector_id)
            return
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                action()
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _connector(self) -> dict[str, Any]:
        return self.client.get_connector(self.connector_id)

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any]) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        trigger()
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            # QUEUED after the end is a run the product re-issued for itself (a busy stack): this one is over.
            ended = doc.get("status") in (AppStatus.IDLE.value, AppStatus.QUEUED.value)
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and ended:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: r.externalRecordId, "
                "recordName: r.recordName, isDeleted: r.isDeleted, indexingStatus: r.indexingStatus, "
                "mimeType: r.mimeType, recordType: r.recordType}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.recordName AS recordName, r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, "
                "r.mimeType AS mimeType, r.recordType AS recordType", params)
        rows = [r for r in rows or [] if not str(r.get("externalRecordId") or "").startswith(DRIVE_ROOT_PREFIX)]
        # Kept for the comparison: a deleted record the hub still lists must read as STALE, not vanish.
        self._ext_of_all = {r["id"]: r["externalRecordId"] for r in rows}
        return [r for r in rows if not r.get("isDeleted")]

    def kh_listing(self, user: SecondUser) -> set[str]:
        """The record ids (records and folders) the knowledge hub lists for ``user`` in this connector."""
        seen, page = set(), 1
        while True:
            resp = _get(f"{user.base_url}/api/v1/knowledgeBase/knowledge-hub/nodes", headers=user.headers,
                                params={"flattened": "true", "connectorIds": self.connector_id, "limit": 200,
                                        "page": page}, timeout=user.timeout)
            if resp.status_code in NO_ACCESS_STATUSES:
                return seen
            resp.raise_for_status()
            body = resp.json()
            seen |= {i["id"] for i in body.get("items") or [] if i.get("nodeType") in ("record", "folder")}
            if not (body.get("pagination") or {}).get("hasNext"):
                return seen
            page += 1

    def synced_people(self) -> set[str]:
        """The people the connector reads Drive as: PipesHub accounts that are active Google users."""
        return {u["email"].lower() for u in self.sim.users() if u.get("active")} & pipeshub_accounts(self.client)

    # ---- the oracle -------------------------------------------------------------------------------------

    def meta(self, ids: Iterable[str], readers: dict[str, str]) -> dict[str, dict[str, Any]]:
        """Drive metadata of each item, read as someone who may open it (cached for the test)."""
        for i in ids:
            if i not in self._meta and i in readers:
                self._meta[i] = self.sim.drive(readers[i], f"files/{i}", supportsAllDrives="true",
                                               fields="id,name,mimeType,driveId,parents,modifiedTime,createdTime,"
                                                      "fileExtension,trashed") or {}
        return self._meta

    def forget_meta(self) -> None:
        self._meta = {}

    def oracle(self, scope: Scope | None = None) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
        """Per probed person: (what they must see, everything Google lets them open); and every item in reach."""
        synced = self.synced_people()
        reach: set[str] = set()
        for person in synced:
            reach |= self.sim.listable(person)
        must, may, ok, readers = {}, {}, {}, {}
        creator = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()
        admin = self.sim.admin().lower()
        for email in self.people:
            ids, trash = self.sim.access(email)
            if email == creator:
                # Who creates a connector is linked to the account it authenticates as (AUTHENTICATED_AS, per
                # connector) and sees what that account sees.
                as_ids, as_trash = self.sim.access(admin)
                ids, trash = ids | as_ids, trash | as_trash
            may[email] = ids
            # Shown correctly: open in Google and not in the trash. Beyond the reach only once synced (an item whose
            # owner was suspended after the sync stays: its readers still open it in Google).
            ok[email] = ids - trash
            must[email] = ok[email] & reach
            reader = admin if email == creator else email  # Drive metadata is read as a Google person
            for i in ok[email]:
                readers.setdefault(i, reader)
        if scope and (scope.keep or scope.files_only):
            meta = self.meta(set(readers), readers)
            keep = {i for i in readers if (not scope.files_only or meta.get(i, {}).get("mimeType") != FOLDER)
                    and (scope.keep is None or scope.keep(meta.get(i, {})))}
            must = {e: s & keep for e, s in must.items()}
            ok = {e: s & keep for e, s in ok.items()}
            reach &= keep | {i for i in reach if i not in readers}
        self.shown_ok = ok
        return must, may, reach

    # ---- the comparison ---------------------------------------------------------------------------------

    async def _opens(self, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(email: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (email, record_id), await asyncio.to_thread(_open_status, self.people[email], record_id)

        return dict(await asyncio.gather(*(one(*p) for p in pairs)))

    async def differences(self, scope: Scope | None = None) -> list[Difference]:
        must, may, _ = self.oracle(scope)
        records = await self.records()
        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[r["externalRecordId"]].append(r)
        ext_of = self._ext_of_all
        problems = [Difference("DUPLICATE", "-", ext, {"records": len(rs)}) for ext, rs in by_ext.items() if len(rs) > 1]
        everything_must = set().union(*must.values()) if must else set()
        problems += [Difference("MISSING", "-", ext) for ext in sorted(everything_must - set(by_ext))]
        to_open: list[tuple[str, str]] = []
        listed_by: dict[str, set[str]] = {}
        for email, user in self.people.items():
            listed = {ext_of[i] for i in await asyncio.to_thread(self.kh_listing, user) if i in ext_of}
            listed_by[email] = listed
            for ext in sorted(listed - must[email] - self.shown_ok[email]):
                problems.append(Difference("LEAK" if ext not in may[email] else "STALE", email, ext))
            for ext in sorted((must[email] - listed) & set(by_ext)):
                problems.append(Difference("DENIED", email, ext, {"via": "listing"}))
            # Opening: everything listed must open; a sample of the rest must be refused.
            outside = sorted(set(by_ext) - may[email])
            sample = outside[:: max(1, len(outside) // REFUSE_SAMPLE)][:REFUSE_SAMPLE]
            to_open += [(email, by_ext[ext][0]["id"]) for ext in sorted(listed & self.shown_ok[email]) + sample]
        opened = await self._opens(to_open)
        for (email, rid), status in opened.items():
            ext = ext_of[rid]
            if status != 200 and status not in NO_ACCESS_STATUSES:
                problems.append(Difference("UNSETTLED", email, ext, {"status": status}))
            elif status == 200 and ext not in may[email]:
                problems.append(Difference("LEAK", email, ext, {"via": "open"}))
            elif status != 200 and ext in self.shown_ok[email] and ext in listed_by[email]:
                problems.append(Difference("DENIED", email, ext, {"via": "open", "status": status}))
        return problems

    async def settled_differences(self, scope: Scope | None = None) -> list[Difference]:
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences(scope)
            if not problems or time.monotonic() >= deadline:
                return problems
            await asyncio.sleep(SETTLE_POLL_SEC)

    def explain(self, problems: list[Difference]) -> list[str]:
        """Each person-level difference with the simulator's reason, for the failure message."""
        out = []
        by_person: dict[str, set[str]] = defaultdict(set)
        for p in problems:
            if p.person != "-":
                by_person[p.person].add(p.item)
        why = {e: self.sim.explain(e, ids) for e, ids in by_person.items()}
        for p in problems[:40]:
            out.append(f"{p!r} {json.dumps(why.get(p.person, {}).get(p.item, {}))[:200]}")
        return out

    async def assert_matches_source(self, label: str, scope: Scope | None = None,
                                    allow: Callable[[Difference], bool] | None = None) -> list[Difference]:
        """Every probed person sees exactly what Google lets them open, within the connector's reach and scope.
        ``allow`` names differences a known product bug causes (each test says which, with a strict xfail
        elsewhere); they are returned, not failed on."""
        problems = await self.settled_differences(scope)
        known = [p for p in problems if allow and allow(p)]
        rest = [p for p in problems if p not in known]
        assert not rest, (f"{label}: PipesHub differs from Google Drive in {len(rest)} way(s) "
                          f"({dict(Counter(p.kind for p in rest))}):\n  " + "\n  ".join(self.explain(rest)))
        return known


# ---- known product behaviour -----------------------------------------------------------------------------


def unreadable_discoverable_share(world: DriveWorld) -> Callable[[Difference], bool]:
    """DENIED on an item a person reaches only through a discoverable domain or "anyone" share that no synced person
    may read the permissions of (only owners, organizers, file organizers and writers may: Drive answers a reader
    403). The connector then stores only the grants of the people who listed it (``_fetch_permissions``)."""
    synced = world.synced_people()
    cache: dict[str, bool] = {}

    def allow(p: Difference) -> bool:
        if p.kind != "DENIED" or p.person == "-":
            return False
        key = f"{p.person}|{p.item}"
        if key not in cache:
            why = world.sim.explain(p.person, [p.item]).get(p.item, {})
            sharers = set(world.sim.sharers([p.item]).get(p.item, []))
            cache[key] = set(why.get("via") or []) <= {"domain", "anyone"} and not (sharers & synced)
        return cache[key]

    return allow


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def google_sim() -> GoogleSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Google Workspace simulator this suite syncs from is not configured.",
                           secrets=[SIM_URL_ENV])
    sim = GoogleSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    sim.reset()
    return sim


def _log_in(base_url: str, email: str, password: str, timeout: int) -> str:
    """local_auth.log_in, waiting out the login rate limit (a busy shared stack answers 429)."""
    import local_auth

    for attempt in range(10):
        try:
            return local_auth.log_in(base_url, email, password, timeout)
        except RuntimeError as exc:
            if "429" not in str(exc) or attempt == 9:
                raise
            time.sleep(30)
    raise AssertionError("unreachable")


def _login_existing(client: PipeshubClient, email: str, envs: tuple[str, ...] = EXISTING_PASSWORD_ENVS) -> SecondUser | None:
    """An account that already exists is logged in as it is, never given a new password."""
    graph_user = _wait_for_graph_user(client, email)
    # The accounts other simulator suites made carry the suite's own password; others' are named by the run.
    passwords = [TEST_USER_PASSWORD] if envs == EXISTING_PASSWORD_ENVS else []
    for password in passwords + [os.getenv(env, "") for env in envs]:
        if not password:
            continue
        try:
            token = _log_in(client.base_url, email, password, client.timeout_seconds)
        except Exception as exc:  # noqa: BLE001 - try the next one
            logger.debug("Login as %s refused: %s", email, exc)
            continue
        return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                          email=email, token=token, base_url=client.base_url, timeout=client.timeout_seconds)
    logger.warning("%s already has a PipesHub account this run cannot log in to; not probed", email)
    return None


def _account(client: PipeshubClient, email: str, name: str) -> SecondUser | None:
    for _ in range(RATE_RETRIES):
        resp = requests.post(f"{client.base_url}/api/v1/users", headers=client._headers(),
                             json={"fullName": name, "email": email}, timeout=client.timeout_seconds)
        if resp.status_code != 429:
            break
        time.sleep(RATE_WAIT_SEC)
    if resp.status_code >= 400:
        return _login_existing(client, email)
    created = resp.json()
    graph_user = _wait_for_graph_user(client, email)
    user_id = str(created.get("_id") or created.get("id") or graph_user.get("userId") or "")
    _seed_password(client.org_id, user_id, email)
    return SecondUser(user_id=user_id, graph_id=str(graph_user.get("id") or ""), email=email,
                      token=_log_in(client.base_url, email, TEST_USER_PASSWORD, client.timeout_seconds),
                      base_url=client.base_url, timeout=client.timeout_seconds)


def pick_people(sim: GoogleSim, admin_email: str) -> list[tuple[str, str]]:
    """(address, name) of the people to probe: the sync account, every suspended person, people of each domain,
    an outside collaborator, the org's own admin (in no Google account), and an even spread of the rest."""
    users = sorted(sim.users(), key=lambda u: u["email"])
    picked: dict[str, str] = {admin_email.lower(): "PipesHub admin"}
    picked.update({u["email"].lower(): u["display_name"] for u in users if u.get("is_admin") or not u.get("active")})
    for domain in sorted({u["domain"] for u in users}):
        same = [u for u in users if u["domain"] == domain and u.get("active")]
        picked.update({u["email"].lower(): u["display_name"] for u in same[:2]})
    rest = [u for u in users if u["email"].lower() not in picked and u.get("active")]
    picked.update({u["email"].lower(): u["display_name"] for u in rest[:: max(1, len(rest) // PEOPLE)][:PEOPLE]})
    picked.update({x["email"].lower(): x["display_name"] for x in sim.externals()[:1]})
    return sorted(picked.items())


@pytest.fixture(scope="session")
def google_sim_people(google_sim: GoogleSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A logged-in PipesHub account per probed person. New accounts only on reserved domains; kept after the
    session, as the other simulator suites do (a deleted address cannot join the org again)."""
    pipeshub_client._ensure_access_token()
    admin = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()
    accounts = pipeshub_accounts(pipeshub_client)
    people: dict[str, SecondUser] = {}
    for email, name in pick_people(google_sim, admin):
        if email not in accounts and not email.endswith(SAFE_SUFFIXES):
            continue  # no account, and not one this run may create
        if email == admin:
            user = _login_existing(pipeshub_client, email, ("PIPESHUB_TEST_USER_PASSWORD",))
        elif email.endswith(SAFE_SUFFIXES):
            user = _account(pipeshub_client, email, f"Drive sim {name}")
        else:
            user = _login_existing(pipeshub_client, email)
        if user:
            people[email] = user
    assert len(people) >= 15, f"only {len(people)} people could be probed: {sorted(people)}"
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def drive_world(
    google_sim: GoogleSim,
    google_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[DriveWorld, None]:
    google_sim.reset()
    world = DriveWorld(google_sim, pipeshub_client, graph_provider, google_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
        google_sim.reset()
