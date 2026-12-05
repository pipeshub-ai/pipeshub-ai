# pyright: ignore-file

"""Object storage connectors against the connectors-simulator: containers the test owns, and who may open what.

Shared by the ``gcs_sim``, ``azure_blob_sim`` and ``azure_files_sim`` suites. Each has a ``Source`` (its
``sim_source.py``) that makes containers (buckets, blob containers, file shares) in the simulator through the
vendor's own API, and reads the simulator's oracle (``/_sim/<sim>/expected``) for what a complete sync holds.

None of these connectors writes per-object permissions: who may open their records is who may use the connector. On a
stack that manages that (``GET /api/v1/connectors/<id>/access`` answers), a new connector is open to its creator only
until it is shared with people, teams or everyone; elsewhere a team connector is open to every member of the org.
Every probed person opens every record (``GET /api/v1/knowledgeBase/record/:id``) and must get exactly that. The
differences:

  LEAK          a person opens a record they were not given the connector for
  DENIED        a person given the connector cannot open one of its records
  MISSING       a file or folder inside the sync's scope has no live record
  STALE         a live record of a file or folder that is gone, or of a container the credential may no longer list
  OUT_OF_SCOPE  a live record of a file or folder the sync filters leave out
  EXTRA         a live record that names nothing the source has had
  DUPLICATE     two live records for one file or folder
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from helper.kb_sharing import create_team, delete_team
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable, Iterator

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("object-storage-sim")

SYNC_TIMEOUT_SEC = int(os.getenv("OBJECT_STORAGE_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("OBJECT_STORAGE_SIM_SETTLE_TIMEOUT_SEC", "60"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
SLOW_API_SEC = 10
UPLOAD_CONCURRENCY = 8
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
# Domain of the PipesHub accounts the suites make; nothing is ever mailed to them.
PEOPLE_DOMAIN = "simcorp.example.com"
# label prefix -> what the access tests give that person: the connector itself, a team that is given it, a team that
# is not, or nothing.
PEOPLE = (
    *(f"member-{i:02d}" for i in range(1, 9)),
    "granted-1", "granted-2",
    "team-a-1", "team-a-2", "team-a-3",
    "team-b-1",
)
TEAMS = ("team-a", "team-b")


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it or a gateway hiccups (429, 502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


def list_filter(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": values}


def multiselect(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "multiselect", "value": values}


def date_filter(after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}


def folders_of(key: str) -> list[str]:
    """The folder paths a key implies: every proper prefix, empty segments skipped; ``a/b/`` is the folder a/b."""
    parts = [p for p in key.rstrip("/").split("/") if p]
    return ["/".join(parts[:i]) for i in range(1, len(parts))] + (["/".join(parts)] if key.endswith("/") and parts else [])


def base_layout() -> dict[str, list[str]]:
    """Three containers of nested folders: what most tests start from."""
    return {
        "docs": ["readme.md", "notes.txt", "guides/setup.md", "guides/faq.txt", "reports/2025/q4.pdf",
                 "reports/2026/q1.pdf", "reports/2026/q2.pdf", "reports/2026/drafts/q3.docx"],
        "data": ["schema.json", "exports/users.csv", "exports/teams.csv", "raw/2026/01/events.json",
                 "raw/2026/02/events.json"],
        "media": ["deck.pptx", "images/logo.png", "images/banner.jpg", "video/intro.txt"],
    }


class Sim:
    """A simulator's control API (``/_sim/...``, never faulted)."""

    def __init__(self, base_url: str, fault_tag: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.fault_tag = fault_tag
        self.timeout = timeout
        self.http = requests.Session()
        self._armed_at = ""

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    # ---- faults: the fault file may be shared with other simulators, so only this suite's rules are touched ----

    def _others(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        current = self.call("GET", "/_sim/faults")
        rules = current.get("rules") or []
        return current, [r for r in rules if (r.get("effect") or {}).get("message") != self.fault_tag]

    def set_faults(self, *rules: dict[str, Any]) -> None:
        self._armed_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        _, others = self._others()
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": others + list(rules)})

    def clear_faults(self) -> None:
        current, others = self._others()
        if len(others) != len(current.get("rules") or []):
            self.call("PUT", "/_sim/faults", {"enabled": bool(current.get("enabled")) and bool(others), "rules": others})

    def faults_fired(self, path_part: str) -> list[dict[str, Any]]:
        """The faults served on paths holding ``path_part`` (a container of this run) since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if path_part in str(e.get("path", "")) and str(e.get("at", "")) >= self._armed_at]

    def fault(self, path_regex: str, code: int = 503, *, query_regex: str | None = None, method: str = "GET",
              **trigger: Any) -> dict[str, Any]:
        rule: dict[str, Any] = {"match": {"path_regex": path_regex, "method": method},
                                "effect": {"type": "status", "code": code, "message": self.fault_tag}}
        if query_regex:
            rule["match"]["query_regex"] = query_regex
        if trigger:
            rule["trigger"] = trigger
        return rule


class Source:
    """One test's containers in one simulator, through the vendor's own API. Each suite subclasses it."""

    label: str                      # "gcs", "azblob", "azfiles"
    connector_type: str             # "GCS", "Azure Blob", "Azure Files"
    container_filter: str           # sync filter key naming containers
    auth_type: str
    real_directories = False        # folders exist by themselves (a file share), not only as prefixes of keys

    def __init__(self, sim: Sim) -> None:
        self.sim = sim
        self.run = uuid.uuid4().hex[:6]
        self.made: list[str] = []

    def name(self, short: str) -> str:
        """The full name of this run's container ``short``."""
        return f"its-{self.run}-{short}"

    # -- to implement ------------------------------------------------------------------------------------------
    def auth(self) -> dict[str, Any]:
        raise NotImplementedError

    def create(self, container: str) -> None:
        raise NotImplementedError

    def put(self, container: str, key: str, data: bytes) -> None:
        raise NotImplementedError

    def delete(self, container: str, key: str) -> None:
        raise NotImplementedError

    def rename(self, container: str, old: str, new: str, to: str | None = None) -> None:
        raise NotImplementedError

    def drop(self, container: str) -> None:
        raise NotImplementedError

    def listing(self) -> dict[str, dict[str, Any]]:
        """container -> {"listable": bool, "files": [keys], "folders": [paths the vendor has as folders]} for this
        run's containers, from the simulator's oracle for the sync credential."""
        raise NotImplementedError

    def fault_path(self, container: str) -> str:
        raise NotImplementedError

    def setup(self) -> None:
        pass

    def teardown(self) -> None:
        for container in self.made:
            try:
                self.drop(container)
            except Exception:
                logger.exception("Could not remove %s", container)


class People:
    """The probed PipesHub accounts, and the teams the suite made for them."""

    def __init__(self, users: dict[str, SecondUser], teams: dict[str, str]) -> None:
        self.users = users  # label -> account
        self.teams = teams  # team label -> team id


class World:
    """One test's containers, its connector, and the comparison between them."""

    def __init__(self, source: Source, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: People) -> None:
        self.source = source
        self.sim = source.sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.run = source.run
        self.connector_id: str | None = None
        # Who the connector is given to, on a stack that manages it: user labels and team labels; or everyone.
        self.everyone = False
        self.granted_users: set[str] = set()
        self.granted_teams: set[str] = set()
        self.managed: bool | None = None
        self.probe = ["admin", "member-01", "member-02"]
        self.last_report: dict[str, dict[str, int]] = {}
        # Every file and folder the source has had while this test compared: a record of one that is gone is STALE.
        self.ever_known: set[str] = set()
        # The longest the API took to answer for the connector while a run was waited on.
        self.slowest_api = 0.0

    # ---- the source -----------------------------------------------------------------------------------

    def b(self, short: str) -> str:
        return self.source.name(short)

    def make(self, short: str) -> str:
        container = self.b(short)
        self.source.create(container)
        self.source.made.append(container)
        return container

    def body(self, short: str, key: str) -> bytes:
        return f"{self.b(short)}/{key} {uuid.uuid4()}".encode()

    def put(self, short: str, key: str, data: bytes | None = None) -> None:
        self.source.put(self.b(short), key, self.body(short, key) if data is None else data)

    def put_many(self, short: str, keys: Iterable[str]) -> None:
        with ThreadPoolExecutor(UPLOAD_CONCURRENCY) as pool:
            list(pool.map(lambda k: self.put(short, k), list(keys)))

    def load(self, layout: dict[str, Iterable[str]]) -> None:
        """Makes each container of ``layout`` (short name -> keys) and its files; each body names its key."""
        for short, keys in layout.items():
            self.make(short)
            for key in keys:
                self.put(short, key)

    def delete(self, short: str, key: str) -> None:
        self.source.delete(self.b(short), key)

    def rename(self, short: str, old: str, new: str, *, to: str | None = None) -> None:
        self.source.rename(self.b(short), old, new, self.b(to) if to else None)

    def drop(self, short: str) -> None:
        self.source.drop(self.b(short))

    def fault(self, short: str, code: int = 503, **kw: Any) -> dict[str, Any]:
        return self.sim.fault(self.source.fault_path(self.b(short)), code, **kw)

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, layout: dict[str, Iterable[str]] | None = None, *,
                    sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    enable: bool = True, scope: str = "team", auth: dict[str, Any] | None = None) -> str | None:
        """Makes the containers, creates a connector (manual indexing by default: these tests are about what is stored
        and who opens it) and runs its first sync."""
        if layout:
            self.load(layout)
        auth = auth or self.source.auth()
        auth_type = auth.pop("authType", self.source.auth_type)
        instance = patiently(lambda: self.client.create_connector(
            connector_type=self.source.connector_type,
            instance_name=f"{self.source.connector_type} (it-{self.source.label}) {self.run} {uuid.uuid4().hex[:4]}",
            scope=scope, config={"auth": {"authType": auth_type, **auth}}, auth_type=auth_type,
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        # A personal connector is its creator's alone on every stack.
        self.managed = scope == "personal" or self._access_view() is not None
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        filters = {"sync": {"values": sync_filters or {}},
                   "indexing": {"values": MANUAL_INDEXING if manual_indexing else AUTO_INDEXING}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    def set_auth(self, auth: dict[str, Any]) -> None:
        """New credentials, as an admin pastes a rotated key; the connector must be off."""
        auth = {"authType": self.source.auth_type, **auth}
        patiently(lambda: self.client.update_connector_config(self.connector_id, {"auth": auth}))

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *,
                             manual_indexing: bool = True) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does."""
        await self.disable()
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        return await self.enable()

    def remove_connector(self) -> None:
        if os.getenv("OBJECT_STORAGE_SIM_KEEP") == "1":
            logger.warning("Keeping connector %s and its containers for inspection", self.connector_id)
            return
        try:
            self.sim.clear_faults()
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if self.connector_id:
            for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                           lambda: self.client.delete_connector(self.connector_id)):
                try:
                    patiently(action)
                except (PipeshubClientError, requests.RequestException):
                    logger.exception("Teardown of connector %s failed", self.connector_id)
        self.source.teardown()

    # ---- who the connector is given to ----------------------------------------------------------------

    def _access_view(self) -> dict[str, Any] | None:
        for attempt in range(8):
            resp = self.client.request("GET", f"/api/v1/connectors/{self.connector_id}/access")
            if resp.status_code not in (429, 502, 503):
                break
            time.sleep(min(3 * (attempt + 1), 15))
        # A stack without the route answers 200 with the web app's page.
        is_json = "json" in resp.headers.get("content-type", "")
        return resp.json() if resp.status_code == 200 and is_json else None

    def _access_call(self, method: str, path: str, body: dict[str, Any]) -> None:
        for attempt in range(8):
            resp = self.client.request(method, f"/api/v1/connectors/{self.connector_id}/access{path}", json=body)
            if resp.status_code not in (429, 502, 503):
                break
            time.sleep(min(3 * (attempt + 1), 15))
        assert resp.status_code < 300, f"{method} access{path} {body}: HTTP {resp.status_code} {resp.text[:300]}"

    def share_with_everyone(self, enabled: bool) -> None:
        self._access_call("PUT", "/everyone", {"enabled": enabled})
        self.everyone = enabled

    def _members(self, users: list[str], teams: list[str]) -> dict[str, Any]:
        return {"userIds": [self.people.users[u].user_id for u in users],
                "teamIds": [self.people.teams[t] for t in teams]}

    def grant(self, users: Iterable[str] = (), teams: Iterable[str] = ()) -> None:
        users, teams = list(users), list(teams)
        self._access_call("POST", "/members", self._members(users, teams))
        self.granted_users |= set(users)
        self.granted_teams |= set(teams)

    def revoke(self, users: Iterable[str] = (), teams: Iterable[str] = ()) -> None:
        users, teams = list(users), list(teams)
        self._access_call("DELETE", "/members", self._members(users, teams))
        self.granted_users -= set(users)
        self.granted_teams -= set(teams)

    def may_open(self, label: str) -> bool:
        """Whether a person is given the connector, so may open every one of its records."""
        if label == "admin" or self.everyone:
            return True
        if self.managed is False:
            return True
        if label in self.granted_users:
            return True
        return any(label.startswith(f"{team}-") for team in self.granted_teams)

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _connector(self) -> dict[str, Any]:
        # A sync can keep the API from answering for a while; the wait for its end has its own deadline.
        for attempt in range(8):
            started = time.monotonic()
            try:
                doc = patiently(lambda: self.client.get_connector(self.connector_id))
                took = time.monotonic() - started
                self.slowest_api = max(self.slowest_api, took)
                if took > SLOW_API_SEC:
                    logger.warning("Reading the connector took %.0fs", took)
                return doc
            except requests.Timeout:
                self.slowest_api = max(self.slowest_api, time.monotonic() - started)
                logger.warning("Reading the connector timed out after %.0fs", time.monotonic() - started)
                if attempt == 7:
                    raise
        raise AssertionError("unreachable")

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _ended_after(self, before: int) -> str | None:
        """The outcome of the run that ends after ``before`` and leaves the connector idle."""
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        last = before
        while True:
            doc = self._connector()
            finished = doc.get("lastSyncFinishedAtTimestamp") or 0
            if finished > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if finished > last:
                last = finished
                deadline = time.monotonic() + SYNC_TIMEOUT_SEC
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any], *, queued_retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not queued_retries:
                raise
            await self._ended_after(before)
            return await self._run(trigger, queued_retries=queued_retries - 1)
        outcome = await self._ended_after(before)
        self.remember_source()
        return outcome

    def remember_source(self) -> None:
        try:
            self.ever_known |= self.expected_ids()[2]
        except RuntimeError:
            logger.info("The oracle has no answer for the sync credential now")

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, recordName: r.recordName, isDeleted: r.isDeleted, "
                "indexingStatus: r.indexingStatus, version: r.version}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.recordName AS recordName, r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, "
                "r.version AS version", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def ids(self) -> dict[str, str]:
        """External record id (``<container>/<path>``) -> record id."""
        return {r["externalRecordId"]: r["id"] for r in await self.records()}

    async def record_of(self, short: str, key: str) -> dict[str, Any] | None:
        ext = f"{self.b(short)}/{key.lstrip('/')}"
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    def stream(self, record_id: str) -> requests.Response:
        """The record's content as the admin streams it; any status comes back (a refusal is an answer here)."""
        for attempt in range(6):
            self.client._ensure_access_token()
            resp = requests.get(f"{self.client.base_url}{self.client._stream_record_path(record_id)}",
                                headers=self.client._headers(), timeout=120)
            if resp.status_code not in (429, 502, 503):
                break
            time.sleep(min(2 ** attempt, 15))
        return resp

    def reindex(self, record_id: str) -> requests.Response:
        for attempt in range(6):
            resp = self.client.request("POST", self.client._reindex_record_path(record_id))
            if resp.status_code not in (429, 502, 503):
                break
            time.sleep(min(2 ** attempt, 15))
        return resp

    # ---- the comparison --------------------------------------------------------------------------------

    def expected_ids(self, in_scope: Callable[[str, str, bool], bool] | None = None,
                     listing: dict[str, dict[str, Any]] | None = None) -> tuple[set[str], set[str], set[str]]:
        """What a complete sync holds, as external record ids: (files, folders, every name the source has at all).
        ``in_scope(container, path, is_dir)`` is the sync filters' rule. Where folders are only key prefixes, they are
        the ones in-scope files imply; a file share's directories are asked themselves."""
        files: set[str] = set()
        folders: set[str] = set()
        known: set[str] = set()
        for name, entry in (self.source.listing() if listing is None else listing).items():
            keys = entry.get("files") or []
            dirs = list(entry.get("folders") or [])
            known.update(f"{name}/{k.lstrip('/')}" for k in keys)
            known.update(f"{name}/{f}" for k in [*keys, *(f"{d}/" for d in dirs)] for f in folders_of(k))
            if not entry.get("listable", True):
                continue
            kept = [k for k in keys if not in_scope or in_scope(name, k, False)]
            files.update(f"{name}/{k.lstrip('/')}" for k in kept)
            if self.source.real_directories:
                folders.update(f"{name}/{d}" for d in dirs if not in_scope or in_scope(name, d, True))
                continue
            folders.update(f"{name}/{f}" for k in kept for f in folders_of(k))
            # A folder marker ("a/b/", or an hns directory) is a folder of its own, with its parents.
            folders.update(f"{name}/{f}" for d in dirs if not any(k.startswith(f"{d}/") for k in keys)
                           for f in folders_of(f"{d}/") if not in_scope or in_scope(name, f"{d}/", False))
        return files, folders, known

    def _headers_for(self, label: str) -> tuple[str, dict[str, str]]:
        if label == "admin":
            self.client._ensure_access_token()
            return self.client.base_url, self.client._headers()
        user = self.people.users[label]
        return user.base_url, user.headers

    def _open(self, label: str, record_id: str) -> int:
        """The status of opening a record as a person; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            base, headers = self._headers_for(label)
            resp = requests.get(f"{base}/api/v1/knowledgeBase/record/{record_id}", headers=headers, timeout=60)
            status = resp.status_code
            if status == 401 and label != "admin":
                user = self.people.users[label]
                user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: list[dict[str, Any]], labels: list[str]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(label: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (label, record_id), await asyncio.to_thread(self._open, label, record_id)

        return dict(await asyncio.gather(*(one(label, r["id"]) for r in records for label in labels)))

    async def differences(self, in_scope: Callable[[str, str, bool], bool] | None = None, *,
                          probe: list[str] | None = None, open_records: bool = True) -> list[dict[str, Any]]:
        """Every way PipesHub differs from the source for the probed people. With ``open_records`` off only the graph
        is compared (for listings too big to open)."""
        labels = probe or self.probe
        listing = self.source.listing()
        listable = {name for name, e in listing.items() if e.get("listable", True)}
        files, folders, known = self.expected_ids(in_scope, listing)
        self.ever_known |= known
        wanted = files | folders
        records = await self.records()
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        problems: list[dict[str, Any]] = []
        for ext in sorted(wanted - set(by_external)):
            problems.append({"type": "MISSING", "id": ext, "kind": "folder" if ext in folders else "file"})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "id": ext, "records": len(recs)})
            if ext in wanted:
                continue
            if ext.endswith("/") and ext.rstrip("/") in wanted:
                problems.append({"type": "DUPLICATE", "id": ext, "of": ext.rstrip("/")})
                continue
            if ext in known:
                kind = "OUT_OF_SCOPE" if ext.split("/", 1)[0] in listable else "STALE"
            else:
                kind = "STALE" if ext in self.ever_known else "EXTRA"
            problems.append({"type": kind, "id": ext})
        report: dict[str, Counter] = {label: Counter(pipeshub=0) for label in labels}
        if open_records:
            opened = await self._who_opens(records, labels)
            for record in records:
                for label in labels:
                    status = opened[(label, record["id"])]
                    if status != 200 and status not in NO_ACCESS_STATUSES:
                        problems.append({"type": "UNSETTLED", "user": label, "id": record["externalRecordId"],
                                         "status": status})
                        continue
                    report[label]["pipeshub"] += status == 200
                    if status == 200 and not self.may_open(label):
                        problems.append({"type": "LEAK", "user": label, "id": record["externalRecordId"]})
                    elif status != 200 and self.may_open(label) and record["externalRecordId"] in wanted:
                        problems.append({"type": "DENIED", "user": label, "id": record["externalRecordId"],
                                         "status": status})
        for label in labels:
            report[label]["oracle"] = len(wanted) if self.may_open(label) else 0
        self.last_report = {label: dict(c) for label, c in report.items()} if open_records else {}
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[str, str, bool], bool] | None = None, *,
                                    allow: Callable[[dict[str, Any]], bool] | None = None,
                                    probe: list[str] | None = None,
                                    open_records: bool = True) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records they should, and nothing is missing, stale or stored twice.
        ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope, probe=probe, open_records=open_records)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        counts = Counter(p["type"] for p in problems)
        logger.info("%s: records expected %d; differences %s; per person (PipesHub opens / expected): %s",
                    label, len(set().union(*self.expected_ids(in_scope)[:2])), dict(counts), self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from the source in {len(problems)} way(s) ({dict(counts)}): "
            f"{problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------


def sim_from_env(env: str, name: str) -> Sim:
    """The ``<name>`` simulator at ``$env``, or a skip (a failure on a run meant to cover it)."""
    url = os.getenv(env, "").strip()
    if not url:
        source_unavailable(f"The {name} simulator this suite syncs from is not configured.", secrets=[env])
    sim = Sim(url, fault_tag=f"{name} suite fault")
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{env}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def object_storage_people(pipeshub_client: PipeshubClient) -> Iterator[People]:
    """Fourteen PipesHub accounts besides the admin, and two teams (``team-a``: three of them, ``team-b``: one). The
    accounts are kept after the session, as the other simulator suites keep theirs: a deleted email cannot join the
    org again."""
    pipeshub_client._ensure_access_token()
    users = {label: source_user_account(pipeshub_client, f"osit-{label}@{PEOPLE_DOMAIN}", f"Storage IT {label}")
             for label in PEOPLE}
    teams = {team: create_team(pipeshub_client, [u.user_id for label, u in users.items() if label.startswith(f"{team}-")])
             for team in TEAMS}
    yield People(users, teams)
    for team_id in teams.values():
        delete_team(pipeshub_client, team_id, strict=False)


@pytest_asyncio.fixture(loop_scope="session")
async def storage_world(
    storage_source: Source,
    object_storage_people: People,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[World, None]:
    """One test's world. Each suite's module provides ``storage_source``."""
    storage_source.setup()
    world = World(storage_source, pipeshub_client, graph_provider, object_storage_people)
    try:
        yield world
    finally:
        world.remove_connector()
