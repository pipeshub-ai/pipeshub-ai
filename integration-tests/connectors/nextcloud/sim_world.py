# pyright: ignore-file

"""Nextcloud against the connectors-simulator: one server, many people's own connectors, and who opens what.

The simulator answers like a Nextcloud 32 server (WebDAV, OCS share API, Activity API v2), generated from a seed:
about forty accounts with homes, group folders with ACLs, external storages, incoming federated shares, and share
cases of every kind aimed at the sync account (``GET /_sim/nextcloud/share_cases``). The PipesHub container reaches
it by its compose service name (``NEXTCLOUD_SIM_CONNECTOR_URL``); this process drives it on the published port
(``NEXTCLOUD_SIM_URL``): its control API (``/_sim/...``, never faulted) and, as any account (the simulator takes any
password), its WebDAV and OCS routes, the way a person changes their files.

The Nextcloud connector is personal: a person signs in with their own Nextcloud account and only they read what it
syncs (``PermissionModel.APP_LEVEL``). So each test returns the simulator to its generated state, gives some
people a connector of their own (created through the API with that person's login), syncs, changes the server, and
syncs again. After a sync the simulator's oracle (``/_sim/nextcloud/expected?user=<uid>``: Nextcloud's own rules
for shares, group folders, storages, trash) says what each account sees. For each connector:

  MISSING        an item its owner's account sees (download allowed, inside the sync filters) has no live record
  STALE          a live record of an item the account no longer sees, or that the sync filters leave out
  DUPLICATE      two live records for one item
  WRONG_NAME     a record's name is not the item's name (a rename not followed)
  WRONG_PARENT   a record hangs under another folder than the item (a move not followed)
  OLD_CONTENT    a file record's revision is not the file's etag (an edit not followed)
  DENIED         the owner cannot open one of their connector's records
  LEAK           anybody else (another probed person, or the admin who created none of it) opens one
  UNSETTLED      opening a record answered neither 200 nor a refusal (a 5xx after retries)

Folder etags are not compared: Nextcloud moves a folder's etag whenever anything below it changes, and nothing
reads a folder record's revision. An item at two paths (a share inside a share) is not checked for its parent.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("nextcloud-sim")

CONNECTOR_TYPE = "Nextcloud"
SIM_URL_ENV = "NEXTCLOUD_SIM_URL"
CONNECTOR_URL = os.getenv("NEXTCLOUD_SIM_CONNECTOR_URL", "http://nextcloud-sim")
SYNC_UID = "pipeshub-sync"
# The simulator signs any account in with any password but another account's app password.
APP_PASSWORD = "it-nextcloud-app-password"
SYNC_TIMEOUT_SEC = int(os.getenv("NEXTCLOUD_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("NEXTCLOUD_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
# Records of a connector that each person who does not own it tries to open.
LEAK_SAMPLE = 3
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
ADMIN = "admin"
# OCS share types and permission bits (Nextcloud's IShare / Constants).
SHARE_USER, SHARE_GROUP, SHARE_LINK = 0, 1, 3
READ, UPDATE, CREATE, DELETE, SHARE = 1, 2, 4, 8, 16
# The suite takes long on a busy stack; CI's shard runs the cases not marked ``long_case``, and
# NEXTCLOUD_SIM_ALL=1 (a dispatch of nextcloud_sim) runs every case.
long_case = pytest.mark.skipif(os.getenv("NEXTCLOUD_SIM_ALL", "") != "1",
                               reason="a long nextcloud_sim case: set NEXTCLOUD_SIM_ALL=1 to run it")


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(path_regex: str, code: int = 503, method: str | None = None, **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule: matching requests answer ``code`` in Nextcloud's error shape (Sabre XML under
    /remote.php, the OCS envelope under /ocs). ``trigger`` is e.g. ``first_n=3``."""
    rule: dict[str, Any] = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def rate_limit(path_regex: str, capacity: int = 5, refill_per_s: float = 2.0) -> dict[str, Any]:
    """A token bucket on matching requests: when empty they answer 429 (Nextcloud sends no Retry-After)."""
    return {"match": {"path_regex": path_regex},
            "effect": {"type": "rate_limit", "capacity": capacity, "refill_per_s": refill_per_s}}


def extension_filter(extensions: list[str], operator: str = "in") -> dict[str, Any]:
    return {"file_extensions": {"operator": operator, "type": "multiselect", "value": extensions}}


def modified_filter(after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {"modified": {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}}


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """A PipesHub API call, retried while the stack rate-limits it (429) or a proxy has a moment (502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {code}" in str(exc) for code in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


class PersonClient(PipeshubClient):
    """The API as one person (their login session), to create and run the personal connector they own."""

    def __init__(self, base_url: str, email: str, timeout_seconds: int = 60) -> None:
        super().__init__(base_url=base_url, timeout_seconds=timeout_seconds)
        self.email = email

    def _fetch_access_token(self) -> None:
        self._access_token = log_in(self.base_url, self.email, self.timeout_seconds)
        self._token_claims = None
        self._set_token_expiry_from_token_response({})


class NextcloudSim:
    """The simulator: its control API, and its WebDAV and OCS routes as any account."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def reset(self) -> None:
        """Back to the generated server: data, clock, knobs; and no faults."""
        self.call("DELETE", "/_sim/faults")
        self.call("POST", "/_sim/reset")
        self.call("POST", "/_sim/calls/reset")

    def expected(self, uid: str = SYNC_UID) -> dict[str, Any]:
        return self.call("GET", "/_sim/nextcloud/expected", user=uid)

    def accounts(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/nextcloud/accounts")["accounts"]

    def share_cases(self) -> dict[str, list[int]]:
        cases: dict[str, list[int]] = defaultdict(list)
        for case, share_id in self.call("GET", "/_sim/nextcloud/share_cases"):
            cases[case].append(int(share_id))
        return cases

    def mutate(self, *steps: dict[str, Any]) -> list[dict[str, Any]]:
        return self.call("POST", "/_sim/nextcloud/mutate", list(steps))

    def knobs(self, **values: Any) -> None:
        self.call("PUT", "/_sim/nextcloud/knobs", values)

    def advance(self, epochs: int = 1, counts: dict[str, int] | None = None) -> dict[str, Any]:
        return self.call("POST", "/_sim/nextcloud/clock/advance", {"epochs": epochs, "counts": counts})

    def set_faults(self, *rules: dict[str, Any]) -> None:
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})

    def clear_faults(self) -> list[dict[str, Any]]:
        """Removes the faults; returns the log of those that fired."""
        fired = self.call("GET", "/_sim/faults/log") or []
        self.call("DELETE", "/_sim/faults")
        return fired

    def calls(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/calls") or {}

    # ---- as an account ------------------------------------------------------------------------------------

    def dav(self, uid: str, method: str, path: str, *, data: bytes | None = None,
            headers: dict[str, str] | None = None) -> requests.Response:
        """A WebDAV request in ``uid``'s files (``path`` relative to their home)."""
        url = f"{self.base_url}/remote.php/dav/files/{quote(uid)}/{quote(path.strip('/'))}"
        resp = self.http.request(method, url, data=data, headers=headers or {}, auth=(uid, APP_PASSWORD),
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"{method} {path} as {uid}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp

    def put(self, uid: str, path: str, content: str) -> None:
        self.dav(uid, "PUT", path, data=content.encode())

    def mkcol(self, uid: str, path: str) -> None:
        self.dav(uid, "MKCOL", path)

    def move(self, uid: str, src: str, dst: str) -> None:
        dest = f"{self.base_url}/remote.php/dav/files/{quote(uid)}/{quote(dst.strip('/'))}"
        self.dav(uid, "MOVE", src, headers={"Destination": dest, "Overwrite": "F"})

    def delete(self, uid: str, path: str) -> None:
        """Moves the item to the trash, as the web UI's delete does."""
        self.dav(uid, "DELETE", path)

    def ocs(self, uid: str, method: str, path: str, data: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/ocs/v2.php/apps/files_sharing/api/v1/{path.lstrip('/')}"
        resp = self.http.request(method, url, data=data, params={"format": "json"}, auth=(uid, APP_PASSWORD),
                                 headers={"OCS-APIRequest": "true"}, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"OCS {method} {path} as {uid}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp.json()["ocs"]["data"]

    def share(self, owner: str, path: str, share_type: int, share_with: str = "", permissions: int = READ) -> int:
        data = {"path": "/" + path.strip("/"), "shareType": share_type, "permissions": permissions}
        if share_with:
            data["shareWith"] = share_with
        return int(self.ocs(owner, "POST", "shares", data)["id"])


class Connector:
    """One person's Nextcloud connector."""

    def __init__(self, owner: str, uid: str, client: PipeshubClient, connector_id: str) -> None:
        self.owner = owner  # the probed person's key (an email, or ADMIN)
        self.uid = uid
        self.client = client
        self.id = connector_id


class NextcloudWorld:
    """One test's server state, the connectors people made for it, and the comparison between them."""

    def __init__(self, sim: NextcloudSim, admin: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.admin = admin
        self.graph = graph_provider
        self.people = people
        self.connectors: list[Connector] = []
        self.last_report: dict[str, dict[str, int]] = {}
        self._clients: dict[str, PipeshubClient] = {}
        self._fault_rules: list[dict[str, Any]] = []

    # ---- set-up ---------------------------------------------------------------------------------------

    def reset(self) -> None:
        self.sim.reset()

    def uid_of(self, email: str) -> str:
        return next(a["uid"] for a in self.sim.accounts() if (a["email"] or "").lower() == email and not a["deleted"])

    def client_of(self, owner: str) -> PipeshubClient:
        if owner == ADMIN:
            return self.admin
        if owner not in self._clients:
            self._clients[owner] = PersonClient(self.admin.base_url, owner, self.admin.timeout_seconds)
        return self._clients[owner]

    async def connect(self, owner: str, uid: str | None = None, *, sync_filters: dict[str, Any] | None = None,
                      manual_indexing: bool = True, password: str = APP_PASSWORD,
                      enable: bool = True) -> Connector:
        """``owner`` (a probed person's email, or ADMIN) creates a connector for Nextcloud account ``uid`` (their own
        by default) and, unless ``enable`` is False, runs its first sync. Manual indexing by default: these tests are
        about what is synced and who opens it, and indexing every file would only slow them."""
        uid = uid or self.uid_of(owner)
        client = self.client_of(owner)
        config = {"auth": {"baseUrl": CONNECTOR_URL, "username": uid, "password": password}}
        instance = patiently(lambda: client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Nextcloud (it-nextcloud) {uuid.uuid4().hex[:8]}",
            scope="personal", config=config))
        assert instance.connector_id, "Connector must have a valid ID"
        connector = Connector(owner, uid, client, instance.connector_id)
        self.connectors.append(connector)
        self.set_filters(connector, sync_filters, manual_indexing=manual_indexing)
        if enable:
            await self.enable(connector)
        return connector

    def set_filters(self, connector: Connector, sync_filters: dict[str, Any] | None = None, *,
                    manual_indexing: bool = True, indexing: dict[str, Any] | None = None) -> None:
        values = dict(MANUAL_INDEXING if manual_indexing else AUTO_INDEXING)
        values.update(indexing or {})
        filters = {"sync": {"values": sync_filters or {}}, "indexing": {"values": values}}
        patiently(lambda: connector.client.update_connector_filters_sync_config(connector.id, filters=filters))

    async def enable(self, connector: Connector) -> str | None:
        return await self._run(connector, lambda: connector.client.toggle_sync(connector.id, enable=True))

    async def disable(self, connector: Connector) -> None:
        await self._wait_idle(connector)
        patiently(lambda: connector.client.toggle_sync(connector.id, enable=False))

    async def change_filters(self, connector: Connector, sync_filters: dict[str, Any] | None = None, *,
                             manual_indexing: bool = True, indexing: dict[str, Any] | None = None) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome
        of the sync that follows."""
        await self.disable(connector)
        self.set_filters(connector, sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        return await self.enable(connector)

    async def set_password(self, connector: Connector, password: str) -> str | None:
        """What the product tells a person whose app password was rejected: turn the connector off, save a new
        password, turn it on. Returns the outcome of the sync that follows."""
        await self.disable(connector)
        auth = {"auth": {"baseUrl": CONNECTOR_URL, "username": connector.uid, "password": password}}
        resp = connector.client.request("PUT", f"/api/v1/connectors/{connector.id}/config/auth", json=auth)
        assert resp.status_code < 400, f"saving the new app password answered {resp.status_code}: {resp.text[:300]}"
        return await self.enable(connector)

    def remove_connectors(self) -> None:
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("NEXTCLOUD_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connectors %s for inspection", [c.id for c in self.connectors])
            return
        for connector in self.connectors:
            for action in (lambda c=connector: c.client.toggle_sync(c.id, enable=False),
                           lambda c=connector: c.client.delete_connector(c.id)):
                try:
                    patiently(action)
                except (PipeshubClientError, requests.RequestException):
                    logger.exception("Teardown of connector %s failed", connector.id)

    def faults(self, *rules: dict[str, Any]) -> None:
        self.sim.set_faults(*rules)
        self._fault_rules = list(rules)

    def clear_faults(self) -> list[dict[str, Any]]:
        """Removes the faults, failing when none fired: a test whose fault the connector never reached proves
        nothing."""
        fired, rules = self.sim.clear_faults(), self._fault_rules
        self._fault_rules = []
        assert not rules or fired, f"no injected fault fired, so the test proves nothing: {rules}"
        return fired

    # ---- runs ----------------------------------------------------------------------------------------------

    def _doc(self, connector: Connector) -> dict[str, Any]:
        return patiently(lambda: connector.client.get_connector(connector.id))

    async def _wait_idle(self, connector: Connector) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._doc(connector).get("status") in running:
            assert time.monotonic() < deadline, f"connector {connector.id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _ended_after(self, connector: Connector, before: int) -> str | None:
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._doc(connector)
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s (%s) ended: %s", connector.id, connector.uid, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {connector.id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, connector: Connector, trigger: Callable[[], Any], *, queued_retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded. A sync of this
        connector already queued is waited out and this one triggered after it."""
        await self._wait_idle(connector)
        before = self._doc(connector).get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not queued_retries:
                raise
            await self._ended_after(connector, before)
            return await self._run(connector, trigger, queued_retries=queued_retries - 1)
        return await self._ended_after(connector, before)

    async def sync(self, connector: Connector | None = None, *, full: bool = False) -> str | None:
        connector = connector or self.connectors[0]
        return await self._run(connector, lambda: connector.client.resync_connector(connector.id, full_sync=full))

    async def enable_all(self) -> list[str | None]:
        """The first sync of every connector made with ``enable=False``, side by side."""
        return list(await asyncio.gather(*(self.enable(c) for c in self.connectors)))

    async def sync_all(self, *, full: bool = False) -> list[str | None]:
        return list(await asyncio.gather(*(self.sync(c, full=full) for c in self.connectors)))

    async def records(self, connector: Connector | None = None) -> list[dict[str, Any]]:
        connector = connector or self.connectors[0]
        params = {"c": connector.id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, recordName: r.recordName, isDeleted: r.isDeleted, indexingStatus: "
                "r.indexingStatus, externalRevisionId: r.externalRevisionId, externalParentId: r.externalParentId}",
                bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.recordName AS recordName, r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, "
                "r.externalRevisionId AS externalRevisionId, r.externalParentId AS externalParentId", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def record_of(self, file_id: int | str, connector: Connector | None = None) -> dict[str, Any] | None:
        return next((r for r in await self.records(connector) if r["externalRecordId"] == str(file_id)), None)

    def item_at(self, path: str, uid: str = SYNC_UID) -> dict[str, Any]:
        """The oracle's item at ``path`` in ``uid``'s tree."""
        path = path.strip("/")
        return next(i for i in self.sim.expected(uid)["items"] if path in i["paths"])

    # ---- the comparison --------------------------------------------------------------------------------

    def _open(self, who: str, record_id: str) -> int:
        """The status of opening a record as ``who``; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            if who == ADMIN:
                headers, base, timeout = self.admin._headers(), self.admin.base_url, self.admin.timeout_seconds
            else:
                user = self.people[who]
                headers, base, timeout = user.headers, user.base_url, user.timeout
            resp = requests.get(f"{base}/api/v1/knowledgeBase/record/{record_id}", headers=headers, timeout=timeout)
            status = resp.status_code
            if status == 401:
                if who == ADMIN:
                    self.admin._invalidate_access_token()
                else:
                    user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, pairs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(who: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (who, record_id), await asyncio.to_thread(self._open, who, record_id)

        return dict(await asyncio.gather(*(one(*pair) for pair in set(pairs))))

    async def differences(self, in_scope: Callable[[dict[str, Any]], bool] | None = None,
                          probed: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Every way PipesHub differs from Nextcloud. ``in_scope(item)`` is the sync filters' rule (an oracle item),
        applied to every connector; ``probed`` is who else tries the connectors' records (every person with a
        PipesHub account here, and the admin, by default)."""
        probed = list(probed if probed is not None else [ADMIN, *self.people])
        problems: list[dict[str, Any]] = []
        report: dict[str, dict[str, int]] = {}
        pairs: list[tuple[str, str]] = []
        per_connector: list[tuple[Connector, list[dict[str, Any]]]] = []
        for connector in self.connectors:
            view = self.sim.expected(connector.uid)
            items = {i["fileId"]: i for i in view["items"]}
            id_at = {p: i["fileId"] for i in view["items"] for p in i["paths"]}
            wanted = {fid for fid, i in items.items()
                      if not i["downloadDisabled"] and (in_scope is None or in_scope(i))}
            records = await self.records(connector)
            per_connector.append((connector, records))
            by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for record in records:
                by_ext[record["externalRecordId"]].append(record)
            tag = {"connector": connector.uid}
            problems += [{"type": "MISSING", **tag, "item": items[f]["path"], "id": f} for f in wanted - set(by_ext)]
            for ext, recs in by_ext.items():
                item = items.get(ext)
                if len(recs) > 1:
                    problems.append({"type": "DUPLICATE", **tag, "item": recs[0]["recordName"], "id": ext})
                if ext not in wanted:
                    problems.append({"type": "STALE", **tag, "item": recs[0]["recordName"], "id": ext,
                                     "in_nextcloud": item is not None})
                    continue
                record = recs[0]
                if record["recordName"] != item["name"]:
                    problems.append({"type": "WRONG_NAME", **tag, "item": item["path"], "name": record["recordName"]})
                if len(item["paths"]) == 1:
                    parent = id_at.get(item["path"].rsplit("/", 1)[0]) if "/" in item["path"] else None
                    if (record.get("externalParentId") or None) != parent:
                        problems.append({"type": "WRONG_PARENT", **tag, "item": item["path"],
                                         "parent": record.get("externalParentId"), "expected": parent})
                if not item["isFolder"] and record.get("externalRevisionId") != item["etag"]:
                    problems.append({"type": "OLD_CONTENT", **tag, "item": item["path"]})
            report[connector.uid] = {"oracle": len(wanted), "records": len(by_ext)}
            pairs += [(connector.owner, r["id"]) for r in records]
            sample = sorted(records, key=lambda r: r["id"])[:LEAK_SAMPLE]
            pairs += [(who, r["id"]) for who in probed if who != connector.owner for r in sample]
        opened = await self._who_opens(pairs)
        for connector, records in per_connector:
            ids = {r["id"]: r["recordName"] for r in records}
            for (who, record_id), status in opened.items():
                if record_id not in ids:
                    continue
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "connector": connector.uid, "user": who,
                                     "item": ids[record_id], "status": status})
                elif who == connector.owner and status != 200:
                    problems.append({"type": "DENIED", "connector": connector.uid, "user": who,
                                     "item": ids[record_id], "status": status})
                elif who != connector.owner and status == 200:
                    problems.append({"type": "LEAK", "connector": connector.uid, "user": who, "item": ids[record_id]})
            report[connector.uid]["owner_opens"] = sum(1 for (w, r), s in opened.items()
                                                       if w == connector.owner and r in ids and s == 200)
        self.last_report = report
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[dict[str, Any]], bool] | None = None,
                                    *, allow: Callable[[dict[str, Any]], bool] | None = None,
                                    probed: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Every connector holds exactly what its account sees in Nextcloud, its owner opens all of it and nobody
        else any of it. ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope, probed)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per connector (oracle / records / owner opens): %s", label, self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from Nextcloud in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per connector: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------

# The Nextcloud accounts (by e-mail) the suite gives a PipesHub login: the sync account, people who reach the shared
# items only through groups and group folders, people with large and small homes, and the admin account. Every one
# of them has an e-mail in the simulator's generated server (seed 42, preset small).
PROBED = (
    "svc-pipeshub-sync@simcorp.example.com",
    "admin@simcorp.example.com",
    "angela.smith@simcorp.example.com",
    "dominic.smith@simcorp.example.com",
    "john.armstrong@simcorp.example.com",
    "nicole.flowers@simcorp.example.com",
    "paul.hill@simcorp.example.com",
    "charles.scott@simcorp.example.com",
    "andrew.parker@simcorp.example.com",
    "kimberly.wright@simcorp.example.com",
    "michael.dougherty@simcorp.example.com",
    "fred.carpenter@simcorp.example.com",
    "jessica.stout@simcorp.example.com",
    "meredith.mcdaniel@simcorp.example.com",
    "erik.golden@simcorp.example.com",
    "lauren.murray@simcorp.example.com",
)
SYNC_EMAIL = PROBED[0]


@pytest.fixture(scope="session")
def nextcloud_sim() -> NextcloudSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Nextcloud simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = NextcloudSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def nextcloud_sim_people(nextcloud_sim: NextcloudSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for each of PROBED. Kept after the session, as the other simulator suites do: a deleted
    email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    nextcloud_sim.reset()
    names = {(a["email"] or "").lower(): a["display_name"] or a["uid"] for a in nextcloud_sim.accounts()}
    missing = [e for e in PROBED if e not in names]
    assert not missing, f"the simulator's server has no account for {missing}: is it seed 42, preset small?"
    return {email: patiently(lambda e=email: source_user_account(pipeshub_client, e, f"Nextcloud sim {names[e]}"))
            for email in PROBED}


@pytest_asyncio.fixture(loop_scope="session")
async def nextcloud_world(
    nextcloud_sim: NextcloudSim,
    nextcloud_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[NextcloudWorld, None]:
    world = NextcloudWorld(nextcloud_sim, pipeshub_client, graph_provider, nextcloud_sim_people)
    world.reset()
    try:
        yield world
    finally:
        world.remove_connectors()
