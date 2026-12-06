# pyright: ignore-file

"""OneDrive and Outlook against the connectors-simulator's Microsoft Graph: the simulated organisation, a connector of
either kind, and who may open what.

The simulator (``connsim serve graph``) answers Microsoft Graph and Entra ID sign-in over one generated Microsoft 365
organisation: users (members, guests, disabled accounts), security and Microsoft 365 groups (nested too), each person's
OneDrive with files shared with people, groups, "everyone except external users" and sharing links (specific people,
organization, anyone; some expired), folders that break inheritance, locked drives, and each person's mailbox with
folders, attachments, shared mailboxes, delegates and Microsoft 365 group conversations. Both connectors call
Microsoft's fixed host names over HTTPS; the stack routes them to the simulator
(``docker-compose.integration.graph-sim.yml`` over the SharePoint simulator's TLS front). This process drives the
simulator through its control API on the published port (``GRAPH_SIM_URL``) and reads Graph from it as the app.

The oracle is the simulator's ``/_sim/graph/access`` (Microsoft's documented sharing rules), narrowed by what each
connector does on purpose:

  OneDrive  it reads the drives of the people who have a PipesHub account (``_process_users_in_batches``), so an item
            in anybody else's drive is never seen; files without an extension are skipped (``_process_delta_item``).
  Outlook   it reads the mailboxes of the enabled members with a PipesHub account and gives each mail to its mailbox's
            owner only: delegates, people a folder is shared with and members of a shared mailbox do not see it in
            PipesHub. Deleted Items and hidden folders are left out by default. A Microsoft 365 group's conversations
            go to the group's members.

Each probed person is a PipesHub account with a simulated address, logged in. The records the knowledge hub lists for
them, and the records they can open, must be exactly the oracle's. The differences:

  LEAK       a person sees a record Microsoft does not let them open (or, for mail, that is not their own)
  DENIED     a person may open an item, PipesHub has its record, and refuses it
  MISSING    an item in the connector's reach has no live record
  STALE      a record of an item that is gone or outside the sync's scope still shows for someone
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

logger = logging.getLogger("graph-sim")

SIM_URL_ENV = "GRAPH_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("GRAPH_SIM_SYNC_TIMEOUT_SEC", "1200"))
SYNC_POLL_SEC = 10
# PipesHub's rate limit answers 429 on a busy stack: wait this long, this many times, before giving up.
RATE_WAIT_SEC = 15
RATE_RETRIES = 20
SETTLE_TIMEOUT_SEC = int(os.getenv("GRAPH_SIM_SETTLE_TIMEOUT_SEC", "120"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
# Per person, how many records outside their oracle are opened to check they are refused.
REFUSE_SAMPLE = 25
# How many people of the organisation get a PipesHub account and are probed, beyond the special cases.
PEOPLE = int(os.getenv("GRAPH_SIM_PEOPLE", "12"))
# Logins for accounts that already exist (a shared stack): never reseeded, so tried as they are.
EXISTING_PASSWORD_ENVS = ("GRAPH_SIM_EXISTING_PASSWORD", "GRAPH_SIM_EXISTING_PASSWORD_2")
# New PipesHub accounts are made only for addresses on these reserved domains, so no test mails a real person.
SAFE_SUFFIXES = (".example.com", ".example")
# A PipesHub account the organisation does not know: it must see nothing of either connector.
OUTSIDER = "graph-sim-outsider@simcorp.example.com"
FAULT_TAG = "graph_sim suite fault"
NOT_INDEXED = "AUTO_INDEX_OFF"
GRAPH = "https://graph.microsoft.com"
IMMUTABLE = {"Prefer": 'IdType="ImmutableId"'}
CONNECTOR_TYPES = {"onedrive": "OneDrive", "outlook": "Outlook"}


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


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule, tagged so this suite removes only its own (the simulators may share one fault file)."""
    rule: dict[str, Any] = {"match": {"path_regex": path_regex},
                            "effect": {"type": "status", "code": code, "message": FAULT_TAG}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def date_filter(name: str, after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    """A DATETIME sync filter (``modified``, ``created``, ``receivedDate``)."""
    if after_ms and before_ms:
        return {name: {"operator": "is_between", "type": "datetime", "value": {"start": after_ms, "end": before_ms}}}
    if after_ms:
        return {name: {"operator": "is_after", "type": "datetime", "value": {"start": after_ms, "end": None}}}
    return {name: {"operator": "is_before", "type": "datetime", "value": {"start": None, "end": before_ms}}}


def test_certificate() -> tuple[str, str]:
    """A self-signed certificate and its PKCS#8 key, made for this run (the simulator does not check signatures)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pipeshub-graph-sim-it")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2)).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode())


def iso_ms(value: str | None) -> int | None:
    if not value:
        return None
    from datetime import datetime

    return int(datetime.fromisoformat(value).timestamp() * 1000)


class GraphSim:
    """The simulator's control API (``/_sim/...``, never faulted) and, as the app, its Graph API."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()
        self._armed_at = ""

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def reset(self) -> None:
        self.clear_faults()
        self.call("POST", "/_sim/reset")

    # ---- the organisation and the oracle ----

    def tenant(self) -> str:
        return self.call("GET", "/_sim/info")["meta"]["graph_org"]

    def app(self) -> tuple[str, str]:
        """(client id, secret) of an app registration that signs in."""
        apps = self.call("GET", "/_sim/graph/identity/apps")
        a = next(a for a in apps if not a.get("disabled") and not a.get("secret_expired") and a.get("secret")
                 and "Files.Read.All" in a.get("roles", "") and "Mail.Read" in a.get("roles", ""))
        return a["client_id"], a["secret"]

    def users(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/graph/users")

    def access(self, person: str, connector: str) -> dict[str, Any]:
        return self.call("GET", "/_sim/graph/access", person=person, connector=connector)

    def explain(self, person: str, connector: str, ids: Iterable[str]) -> dict[str, Any]:
        ids, out = sorted(ids), {}
        for k in range(0, len(ids), 40):
            out.update(self.call("GET", "/_sim/graph/access", person=person, connector=connector,
                                 explain=",".join(ids[k:k + 40])).get("explain") or {})
        return out

    def advance(self, **counts: int) -> dict[str, list[dict[str, Any]]]:
        """``clock/advance``: random changes of each kind (OneDrive kinds start ``od_``); what changed, by kind."""
        return self.call("POST", "/_sim/graph/clock/advance", {"counts": counts}).get("changes") or {}

    def options(self, **values: Any) -> dict[str, Any]:
        """Vendor behaviour switches; ``/_sim/reset`` puts them back."""
        return self.call("PUT", "/_sim/graph/options", values)

    # ---- faults (only this suite's own) ----

    def _others(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        current = self.call("GET", "/_sim/faults")
        rules = current.get("rules") or []
        return current, [r for r in rules if (r.get("effect") or {}).get("message") != FAULT_TAG]

    def set_faults(self, *rules: dict[str, Any]) -> None:
        from datetime import UTC, datetime

        self._armed_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        _, others = self._others()
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": others + list(rules)})

    def clear_faults(self) -> None:
        current, others = self._others()
        if len(others) != len(current.get("rules") or []):
            self.call("PUT", "/_sim/faults", {"enabled": bool(current.get("enabled")) and bool(others), "rules": others})

    def faults_fired(self) -> list[dict[str, Any]]:
        """The faults served on Graph paths since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if str(e.get("path", "")).startswith("/v1.0/") and str(e.get("at", "")) >= self._armed_at]

    # ---- Graph, as the app (any bearer the simulator did not issue acts as the application) ----

    def graph(self, path: str, method: str = "GET", body: object = None, **params: Any) -> requests.Response:
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        url = url.replace(GRAPH, self.base_url)
        return self.http.request(method, url, params=params or None, json=body, timeout=self.timeout,
                                 headers={"Authorization": "Bearer graph-sim-it-oracle", **IMMUTABLE})

    def pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        """Every item of a paged Graph collection; [] when Graph refuses it (no drive, locked drive)."""
        out, resp = [], self.graph(path, **params)
        while True:
            if not resp.ok:
                return out
            body = resp.json()
            out += body.get("value") or []
            nxt = body.get("@odata.nextLink")
            if not nxt:
                return out
            resp = self.graph(nxt)

    def drive_items(self, oid: str) -> dict[str, dict[str, Any]]:
        """A person's OneDrive, root included: id -> item; {} without one (404) or locked (423)."""
        return {i["id"]: i for i in self.pages(f"/v1.0/users/{oid}/drive/root/delta")}

    def mailbox(self, oid: str) -> dict[str, dict[str, Any]]:
        """A mailbox's messages the folder listing reaches (no hidden folders): iid -> {top, nested, received}; ``top``
        is the top-level folder's name, ``nested`` whether the mail sits in a folder below it."""
        out: dict[str, dict[str, Any]] = {}

        def walk(fid: str, top: str, nested: bool) -> None:
            for m in self.pages(f"/v1.0/users/{oid}/mailFolders/{fid}/messages",
                                **{"$select": "id,receivedDateTime", "$top": 100}):
                out[m["id"]] = {"top": top, "nested": nested, "received": m.get("receivedDateTime")}
            for c in self.pages(f"/v1.0/users/{oid}/mailFolders/{fid}/childFolders", **{"$top": 100}):
                walk(c["id"], top, True)

        for f in self.pages(f"/v1.0/users/{oid}/mailFolders", **{"$top": 100}):
            walk(f["id"], f["displayName"], False)
        return out

    def group_posts(self) -> dict[str, dict[str, str]]:
        """Every live post of every Microsoft 365 group: post id -> {group, group_mail, received}."""
        out = {}
        for g in self.pages("/v1.0/groups", **{"$top": 100}):
            if "Unified" not in (g.get("groupTypes") or []):
                continue
            for t in self.pages(f"/v1.0/groups/{g['id']}/threads"):
                for p in self.pages(f"/v1.0/groups/{g['id']}/threads/{t['id']}/posts"):
                    out[p["id"]] = {"group": g["id"], "group_mail": (g.get("mail") or "").lower(),
                                    "received": p.get("receivedDateTime")}
        return out


@dataclass
class Scope:
    """What a sync's filters leave in: ``keep(meta)`` over an item's Graph metadata (None keeps everything)."""

    keep: Callable[[dict[str, Any]], bool] | None = None


@dataclass
class Difference:
    kind: str
    person: str
    item: str
    detail: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"{self.kind}({self.person}, {self.item}, {self.detail})"


@dataclass
class Oracle:
    must: dict[str, set[str]]     # per person: what they must see
    may: dict[str, set[str]]      # per person: what showing them is no leak
    reach: set[str]               # every item a complete sync holds
    meta: dict[str, dict[str, Any]]


class GraphWorld:
    """One test's connector (OneDrive or Outlook) over the simulated organisation, and the comparison."""

    def __init__(self, kind: str, sim: GraphSim, client: PipeshubClient, graph: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.kind = kind
        self.sim = sim
        self.client = _Patient(client)
        self.graph = graph
        self.people = people
        self.connector_id: str | None = None
        self._users: list[dict[str, Any]] | None = None

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, *, filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None, enable: bool = True) -> str | None:
        if reuse := os.getenv(f"GRAPH_SIM_REUSE_{self.kind.upper()}"):  # debugging: an existing connector (kept)
            self.connector_id = reuse
            return await self.sync()
        client_id, secret = self.sim.app()
        values = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": manual_indexing}, **(indexing or {})}
        auth = {"authType": "OAUTH_ADMIN_CONSENT", "clientId": client_id, "tenantId": self.sim.tenant(),
                "hasAdminConsent": True}
        if self.kind == "onedrive":   # a new OneDrive connector signs in with a certificate, not a secret
            auth["certificate"], auth["privateKey"] = test_certificate()
        else:
            auth["clientSecret"] = secret
        config = {"auth": auth, "filters": {"indexing": {"values": values}, **({"sync": {"values": filters}} if filters else {})}}
        settings = dict(instance_name=f"{CONNECTOR_TYPES[self.kind]} (it-{self.kind}) {uuid.uuid4().hex[:6]}",
                        scope="team", config=config, auth_type="OAUTH_ADMIN_CONSENT")
        instance = (self.client.create_connector(connector_type="OneDrive", **settings) if self.kind == "onedrive"
                    else self.client.create_connector(connector_type="Outlook", **settings))
        assert instance.connector_id, "the connector has an id"
        self.connector_id = instance.connector_id
        return await self.enable() if enable else None

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def set_filters(self, filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None) -> None:
        """New filters: the product takes them only while the connector is off; ``enable`` syncs again."""
        await self._wait_idle()
        self.client.toggle_sync(self.connector_id, enable=False)
        body: dict[str, Any] = {"sync": {"values": filters or {}}}
        if indexing is not None:
            body["indexing"] = {"values": indexing}
        self.client.update_connector_filters_sync_config(self.connector_id, filters=body)

    def remove_connector(self) -> None:
        if os.getenv("GRAPH_SIM_KEEP_CONNECTOR") == "1" or os.getenv(f"GRAPH_SIM_REUSE_{self.kind.upper()}"):
            logger.warning("Keeping connector %s", self.connector_id)
            return
        try:
            self.sim.clear_faults()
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
        """Live records: id, externalRecordId, recordName, recordType, indexingStatus, and ``anchor``: the oracle id
        it answers to (its own; an attachment's mail for an attachment)."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c LET p = FIRST(FOR e IN recordRelations FILTER e._to == r._id "
                "AND e.relationshipType == 'ATTACHMENT' FOR x IN records FILTER x._id == e._from RETURN x.externalRecordId) "
                "RETURN {id: r._key, externalRecordId: r.externalRecordId, recordName: r.recordName, isDeleted: r.isDeleted, "
                "indexingStatus: r.indexingStatus, recordType: r.recordType, parent: p}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) OPTIONAL MATCH (p:Record)-[:NODE_RELATION {relationshipType: 'ATTACHMENT'}]->(r) "
                "RETURN r.id AS id, r.externalRecordId AS externalRecordId, r.recordName AS recordName, "
                "r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, r.recordType AS recordType, "
                "head(collect(p.externalRecordId)) AS parent", params)
        out = []
        for r in rows or []:
            if r.get("isDeleted"):
                continue
            r["anchor"] = r.get("parent") or r["externalRecordId"]
            out.append(r)
        return out

    def kh_listing(self, user: SecondUser) -> set[str]:
        """The record ids (records and folders) the knowledge hub lists for ``user`` in this connector."""
        seen, page = set(), 1
        while True:
            resp = _get(f"{user.base_url}/api/v1/knowledgeBase/knowledge-hub/nodes", headers=user.headers,
                        params={"flattened": "true", "connectorIds": self.connector_id, "limit": 200, "page": page},
                        timeout=user.timeout)
            if resp.status_code in NO_ACCESS_STATUSES:
                return seen
            resp.raise_for_status()
            body = resp.json()
            seen |= {i["id"] for i in body.get("items") or [] if i.get("nodeType") in ("record", "folder")}
            if not (body.get("pagination") or {}).get("hasNext"):
                return seen
            page += 1

    # ---- the organisation -------------------------------------------------------------------------------

    def users(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._users is None or refresh:
            self._users = self.sim.users()
        return self._users

    def user(self, email: str) -> dict[str, Any]:
        return next(u for u in self.users() if u["email"].lower() == email.lower())

    def synced_people(self) -> dict[str, dict[str, Any]]:
        """The people whose drive or mailbox the connector reads: organisation people with a PipesHub account.
        Outlook: enabled members only (guests have no mailbox here). OneDrive: disabled accounts too, since what they
        shared stays visible to others (``OneDriveConnector._sync_users``)."""
        accounts = pipeshub_accounts(self.client)
        out = {}
        for u in self.users(refresh=True):
            if u["email"].lower() not in accounts or (self.kind == "outlook" and not u.get("active")):
                continue
            if self.kind == "outlook" and u.get("user_type") == "Guest":
                continue
            out[u["email"].lower()] = u
        return out

    # ---- the oracle -------------------------------------------------------------------------------------

    def oracle(self, scope: Scope | None = None) -> Oracle:
        return self._onedrive_oracle(scope) if self.kind == "onedrive" else self._outlook_oracle(scope)

    def _onedrive_oracle(self, scope: Scope | None) -> Oracle:
        meta: dict[str, dict[str, Any]] = {}
        for u in self.synced_people().values():
            meta.update(self.sim.drive_items(u["oid"]))
        reach = {i for i, m in meta.items() if "file" not in m or "." in m.get("name", "")}
        if scope and scope.keep:
            reach = {i for i in reach if scope.keep(meta[i])}
        must, may = {}, {}
        for email in self.people:
            acc = self.sim.access(email, "onedrive")
            ids = set(acc.get("onedrive_ids") or [])
            may[email] = ids
            must[email] = ids & reach
        return Oracle(must, may, reach, meta)

    def _outlook_oracle(self, scope: Scope | None) -> Oracle:
        synced = self.synced_people()
        meta: dict[str, dict[str, Any]] = {}
        own: dict[str, set[str]] = {}
        for email, u in synced.items():
            box = self.sim.mailbox(u["oid"])
            own_ids = set(self.sim.access(email, "outlook_individual").get("outlook_individual_ids") or [])
            meta.update({i: m | {"mailbox": email} for i, m in box.items()})
            own[email] = {i for i in own_ids if i in box and box[i]["top"] != "Deleted Items"}
        posts = self.sim.group_posts()
        meta.update(posts)
        keep = (lambda i: scope.keep(meta.get(i, {}))) if scope and scope.keep else (lambda i: True)
        must, may = {}, {}
        for email in self.people:
            readable = set(self.sim.access(email, "outlook").get("outlook_ids") or [])
            mine = {i for i in own.get(email, set()) if keep(i)}
            member_posts = set()
            if email in synced:
                why = self.sim.explain(email, "outlook", readable & set(posts))
                member_posts = {p for p, w in why.items() if w.get("reason") == "member" and keep(p)}
            must[email] = mine | member_posts
            # Mail is its owner's alone in PipesHub; a group's conversations are open to whom Microsoft opens them.
            # (Their whole mailbox: mail they deleted still showing is STALE, not a leak.)
            may[email] = {i for i, m in meta.items() if m.get("mailbox") == email} | (readable & set(posts))
        reach = set().union(*must.values()) if must else set()
        for email in synced:
            reach |= {i for i in own[email] if keep(i)}
        return Oracle(must, may, reach, meta)

    # ---- the comparison ---------------------------------------------------------------------------------

    async def _opens(self, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(email: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (email, record_id), await asyncio.to_thread(_open_status, self.people[email], record_id)

        return dict(await asyncio.gather(*(one(*p) for p in pairs)))

    async def differences(self, scope: Scope | None = None) -> list[Difference]:
        o = self.oracle(scope)
        records = await self.records()
        top = [r for r in records if r["anchor"] == r["externalRecordId"]]
        children = [r for r in records if r["anchor"] != r["externalRecordId"]]
        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            by_ext[r["externalRecordId"]].append(r)
        ext_of = {r["id"]: r["externalRecordId"] for r in top}
        problems = [Difference("DUPLICATE", "-", ext, {"records": len(rs)}) for ext, rs in by_ext.items() if len(rs) > 1]
        held = {r["externalRecordId"] for r in top}
        problems += [Difference("MISSING", "-", ext) for ext in sorted(o.reach - held)]
        # Records of items gone from the source or outside the filters that no probed person may open. A full sync
        # unlinks what it no longer sees and deletes it only when fullSyncDelete is out of its default dry run
        # (app/connectors/core/sync/full_sync_delete.py), so such a record may stay; nobody may open it, though.
        orphans = sorted(e for e in held - o.reach if not any(e in o.may[p] for p in o.may))
        openers = sorted((p for p in self.people if o.must[p]), key=lambda p: -len(o.must[p]))[:2]
        to_open: list[tuple[str, str]] = [(p, by_ext[e][0]["id"]) for e in orphans for p in openers]
        listed_by: dict[str, set[str]] = {}
        for email, user in self.people.items():
            listed = {ext_of[i] for i in await asyncio.to_thread(self.kh_listing, user) if i in ext_of}
            listed_by[email] = listed
            for ext in sorted(listed - o.must[email]):
                if ext not in o.may[email]:   # gone from the source: stale; still there: a leak
                    problems.append(Difference("LEAK" if ext in o.meta else "STALE", email, ext))
                elif ext not in o.reach:
                    problems.append(Difference("STALE", email, ext))
            for ext in sorted((o.must[email] - listed) & held):
                problems.append(Difference("DENIED", email, ext, {"via": "listing"}))
            # Opening: everything listed must open; a sample of the rest must be refused; attachments follow their mail.
            outside = sorted(held - o.may[email])
            sample = outside[:: max(1, len(outside) // REFUSE_SAMPLE)][:REFUSE_SAMPLE]
            kids_in = [c for c in children if c["anchor"] in o.must[email]][:REFUSE_SAMPLE]
            kids_out = [c for c in children if c["anchor"] not in o.may[email]]
            kids_out = kids_out[:: max(1, len(kids_out) // REFUSE_SAMPLE)][:REFUSE_SAMPLE]
            to_open += [(email, by_ext[ext][0]["id"]) for ext in sorted(listed) + sample]
            to_open += [(email, c["id"]) for c in kids_in + kids_out]
        anchor_of = {r["id"]: r["anchor"] for r in records}
        for (email, rid), status in (await self._opens(to_open)).items():
            ext = anchor_of[rid]
            label = ext if ext == ext_of.get(rid) else f"{ext} (attachment {rid})"
            if status != 200 and status not in NO_ACCESS_STATUSES:
                problems.append(Difference("UNSETTLED", email, label, {"status": status}))
            elif status == 200 and ext not in o.may[email]:
                problems.append(Difference("LEAK" if ext in o.meta else "STALE", email, label, {"via": "open"}))
            elif status != 200 and ext in o.must[email]:
                problems.append(Difference("DENIED", email, label, {"via": "open", "status": status}))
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
        by_person: dict[str, set[str]] = defaultdict(set)
        for p in problems:
            if p.person != "-":
                by_person[p.person].add(p.item.split(" ")[0])
        why = {e: self.sim.explain(e, self.kind, ids) for e, ids in by_person.items()}

        def reason(p: Difference) -> dict[str, Any]:
            return why.get(p.person, {}).get(p.item.split(" ")[0], {})

        # One line per kind of difference and the simulator's reason, then the first ones in full.
        summary = Counter((p.kind, reason(p).get("reason", ""), ",".join(reason(p).get("via") or [])) for p in problems)
        return ([f"{n} x {k}" for k, n in summary.most_common()]
                + [f"{p!r} {json.dumps(reason(p))[:240]}" for p in problems[:40]])

    async def assert_matches_source(self, label: str, scope: Scope | None = None,
                                    allow: Callable[[Difference], bool] | None = None) -> list[Difference]:
        """Every probed person sees exactly what Microsoft lets them open, within the connector's reach and scope.
        ``allow`` names differences a known product bug causes (each test says which, with a strict xfail
        elsewhere); they are returned, not failed on."""
        problems = await self.settled_differences(scope)
        known = [p for p in problems if allow and allow(p)]
        rest = [p for p in problems if p not in known]
        counts = sorted(len(s) for s in self.oracle(scope).must.values())
        logger.info("%s: %d people probed (items each must see: %s); %d difference(s), %d known",
                    label, len(self.people), counts, len(problems), len(known))
        assert not rest, (f"{label}: PipesHub differs from Microsoft 365 in {len(rest)} way(s) "
                          f"({dict(Counter(p.kind for p in rest))}):\n  " + "\n  ".join(self.explain(rest)))
        return known


# ---- known product behaviour -----------------------------------------------------------------------------


def denied_only_via(world: GraphWorld, prefixes: tuple[str, ...]) -> Callable[[Difference], bool]:
    """DENIED where every grant the simulator names for the person starts with one of ``prefixes``."""
    cache: dict[tuple[str, str], bool] = {}

    def allow(p: Difference) -> bool:
        if p.kind != "DENIED" or p.person == "-":
            return False
        key = (p.person, p.item.split(" ")[0])
        if key not in cache:
            via = world.sim.explain(p.person, world.kind, [key[1]]).get(key[1], {}).get("via") or []
            cache[key] = bool(via) and all(v.startswith(prefixes) for v in via)
        return cache[key]

    return allow


# Graph lists no redeemers of an organization or anyone link, so the connector grants nobody through one
# (OneDriveConnector._convert_to_permissions: "under-shared, never over-shared"). By design, not a bug.
REDEEMED_LINK = ("link:organization=", "link:anonymous=")
# Known bug: _convert_to_permissions reads grantedToV2.user and .group only, so the "Everyone except external users"
# claim (grantedToV2.siteUser, loginName c:0-.f|rolemanager|spo-grid-all-users/<tenant>) is dropped and no member
# gets what it shares. TC-ODSIM-ACC-003 is its strict xfail.
EVERYONE_CLAIM = ("everyone=",)


def leak_because(world: GraphWorld, reasons: tuple[str, ...]) -> Callable[[Difference], bool]:
    """LEAK where the simulator's reason the person may not open the item is one of ``reasons``."""
    cache: dict[tuple[str, str], bool] = {}

    def allow(p: Difference) -> bool:
        if p.kind != "LEAK" or p.person == "-":
            return False
        key = (p.person, p.item.split(" ")[0])
        if key not in cache:
            cache[key] = world.sim.explain(p.person, world.kind, [key[1]]).get(key[1], {}).get("reason") in reasons
        return cache[key]

    return allow


# Known bug: _convert_to_permissions grants the people of a specific-people link (grantedToIdentitiesV2) without
# looking at the link's expirationDateTime, so they keep the item after the link expired. TC-ODSIM-ACC-004.
EXPIRED_LINK = ("expired-link",)


def onedrive_known(world: GraphWorld) -> Callable[[Difference], bool]:
    """The differences the OneDrive comparisons tolerate: redeemed links (design), the everyone claim and expired
    links (bugs, each with its strict xfail)."""
    denied, leak = denied_only_via(world, REDEEMED_LINK + EVERYONE_CLAIM), leak_because(world, EXPIRED_LINK)
    return lambda p: denied(p) or leak(p)


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def graph_sim() -> GraphSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Microsoft Graph simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = GraphSim(url)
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


def pick_people(sim: GraphSim, admin_email: str) -> list[tuple[str, str]]:
    """(address, name) of the people to probe: the org's own admin, every disabled person and guest, an outsider the
    organisation does not know, and an even spread of the members."""
    users = sorted(sim.users(), key=lambda u: u["email"])
    picked: dict[str, str] = {admin_email.lower(): "PipesHub admin", OUTSIDER: "Graph sim outsider"}
    picked.update({u["email"].lower(): u["display_name"] for u in users if not u.get("active") or u["user_type"] == "Guest"})
    rest = [u for u in users if u["email"].lower() not in picked]
    picked.update({u["email"].lower(): u["display_name"] for u in rest[:: max(1, len(rest) // PEOPLE)][:PEOPLE]})
    return sorted(picked.items())


@pytest.fixture(scope="session")
def graph_sim_people(graph_sim: GraphSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A logged-in PipesHub account per probed person. New accounts only on reserved domains (so no test mails a real
    person); kept after the session, as the other simulator suites do (a deleted address cannot join the org again)."""
    pipeshub_client._ensure_access_token()
    admin = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()
    accounts = pipeshub_accounts(pipeshub_client)
    people: dict[str, SecondUser] = {}
    for email, name in pick_people(graph_sim, admin):
        if email not in accounts and not email.endswith(SAFE_SUFFIXES):
            continue  # no account, and not one this run may create
        if email == admin:
            user = _login_existing(pipeshub_client, email, ("PIPESHUB_TEST_USER_PASSWORD",))
        elif email.endswith(SAFE_SUFFIXES) and email not in accounts:
            user = _account(pipeshub_client, email, f"Graph sim {name}")
        else:
            user = _login_existing(pipeshub_client, email)
        if user:
            people[email] = user
    assert len(people) >= 15, f"only {len(people)} people could be probed: {sorted(people)}"
    return people


async def _world(kind: str, sim: GraphSim, people: dict[str, SecondUser], client: PipeshubClient,
                 graph: GraphProviderProtocol) -> AsyncGenerator[GraphWorld, None]:
    sim.reset()
    world = GraphWorld(kind, sim, client, graph, people)
    try:
        yield world
    finally:
        world.remove_connector()
        sim.reset()


@pytest_asyncio.fixture(loop_scope="session")
async def onedrive_sim_world(graph_sim: GraphSim, graph_sim_people: dict[str, SecondUser], pipeshub_client: PipeshubClient,
                         graph_provider: GraphProviderProtocol) -> AsyncGenerator[GraphWorld, None]:
    async for w in _world("onedrive", graph_sim, graph_sim_people, pipeshub_client, graph_provider):
        yield w


@pytest_asyncio.fixture(loop_scope="session")
async def outlook_sim_world(graph_sim: GraphSim, graph_sim_people: dict[str, SecondUser], pipeshub_client: PipeshubClient,
                        graph_provider: GraphProviderProtocol) -> AsyncGenerator[GraphWorld, None]:
    async for w in _world("outlook", graph_sim, graph_sim_people, pipeshub_client, graph_provider):
        yield w
