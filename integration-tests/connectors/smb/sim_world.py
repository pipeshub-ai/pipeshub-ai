# pyright: ignore-file

"""SMB against the connectors-simulator: a generated Windows-style file server served by a real Samba.

``smb-sim`` owns the world and answers a control API (``/_sim/smb/...``); ``smb-samba`` serves it over SMB with NT
ACLs and follows each change by itself. The simulator's oracle (``expected``) lists the records a complete sync
by the sync account must hold, so every test compares the graph with it. The connector is app-level: a team
connector's records are open to everyone in the organisation whatever the NTFS and share ACLs say, which the
access tests check person by person.

  MISSING    an item the sync account sees has no live record
  STALE      a live record of an item that is gone, unreadable to the account, or filtered out
  DUPLICATE  two live records for one item
  KIND       a folder stored as a file, or the other way round
  PARENT     a record hanging from the wrong folder
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from helper.record_access import record_access_status
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

from app.config.constants.arangodb import AppStatus

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("smb-sim")

SIM_URL_ENV = "SMB_SIM_URL"
CONNECTOR_HOST = os.getenv("SMB_SIM_CONNECTOR_HOST", "smb-samba")
SHARE = "Departments"
SYNC_ACCOUNT = "svc-pipeshub-sync"
SYNC_TIMEOUT_SEC = int(os.getenv("SMB_SIM_SYNC_TIMEOUT_SEC", "600"))
POLL_SEC = 3
OPEN_CONCURRENCY = 8
FOLDER_MIME = "text/directory"

# Simulator people (by index) who differ in what the file server grants them: the sync account, ordinary members,
# disabled accounts, guests, users of a trusted domain, people who read almost everything or almost nothing.
PEOPLE = (0, 1, 2, 3, 5, 6, 8, 16, 17, 19, 23, 32, 44, 45, 50)

MANUAL = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTOMATIC = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


class SmbSim:
    """The simulator's control API."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = requests.Session()

    def call(self, method: str, path: str, **params: Any) -> requests.Response:
        resp = self.http.request(method, f"{self.base_url}{path}", params=params, timeout=120)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp

    def wait_applied(self) -> None:
        """Until Samba's disk holds the simulator's current epoch."""
        deadline = time.monotonic() + 300
        while True:
            status = self.call("GET", "/_sim/smb/samba/status").json()
            if status["epoch"] == status["applied"]:
                return
            assert time.monotonic() < deadline, f"Samba never caught up with the simulator: {status}"
            time.sleep(1)

    def reset(self) -> None:
        """Back to the generated world (epoch 0); nothing to do when it was never changed."""
        if self.call("GET", "/_sim/smb/samba/status").json()["epoch"]:
            self.call("POST", "/_sim/reset")
        self.wait_applied()

    def advance(self, count: int) -> list[dict[str, Any]]:
        """The next seeded batch of file-server changes, once Samba serves them."""
        changes = self.call("POST", "/_sim/smb/clock/advance", count=count).json()["changes"]
        self.wait_applied()
        return changes

    def password(self) -> str:
        accounts = self.call("GET", "/_sim/smb/samba/setup").json()["accounts"]
        return next(a["password"] for a in accounts if a["name"] == SYNC_ACCOUNT)

    def people(self) -> dict[int, dict[str, Any]]:
        rows = self.call("GET", "/_sim/smb/principals", limit=10000).json()["principals"]
        return {p["person_idx"]: p for p in rows if p["kind"] == "user" and p["person_idx"] is not None}

    def readable_by(self, person: int, share: str = SHARE) -> set[str]:
        """What the file server itself lets this person open (NTFS and share ACLs)."""
        answer = self.call("GET", "/_sim/smb/access", person=person, share=share).json()
        return set(answer["shares"][0]["readable"])

    def content(self, node_id: int) -> bytes:
        return self.call("GET", f"/_sim/smb/file/{node_id}").content

    def expected(self, share: str = SHARE) -> dict[str, dict[str, Any]]:
        """The records a complete sync holds, by external id, each with its file's size, times and version."""
        listed = self.call("GET", "/_sim/smb/expected", share=share).json()["shares"][0]
        records = {r["externalRecordId"]: r for r in listed.get("records", [])}
        nodes = {}
        for line in self.call("GET", "/_sim/smb/export", share=listed["id"]).text.split("\n"):
            if line:
                node = json.loads(line)
                if node["op"] == "put":
                    nodes[node["id"]] = node
        for record in records.values():
            node = nodes[record["dataNode"]]
            record.update(mtime_ms=node["mtime_ms"], ctime_ms=node["ctime_ms"], version=node["version"],
                          attrs=node["attrs"])
        return records


class SmbSimWorld:
    """One test's connector on one share, and the comparison between it and the simulator."""

    def __init__(self, sim: SmbSim, client: PipeshubClient, graph_provider: GraphProviderProtocol) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.connector_id: str | None = None
        self.share = SHARE

    # ---- the connector --------------------------------------------------------------------------------

    def config(self, **auth: Any) -> dict[str, Any]:
        return {"auth": {"server": CONNECTOR_HOST, "port": "445", "domain": "", "username": SYNC_ACCOUNT,
                         "password": self.sim.password(), "share": self.share, **auth}}

    def create(self, share: str = SHARE, *, scope: str = "team", sync: dict[str, Any] | None = None,
               indexing: dict[str, Any] = MANUAL) -> str:
        self.share = share
        created = self.client.create_connector(
            connector_type="SMB", instance_name=f"smb-sim-{uuid.uuid4().hex[:8]}", scope=scope,
            config=self.config(), auth_type="BASIC_AUTH",
        )
        assert created.connector_id, "Connector must have a valid ID"
        self.connector_id = created.connector_id
        self.set_filters(sync=sync, indexing=indexing)
        return self.connector_id

    def set_filters(self, *, sync: dict[str, Any] | None = None, indexing: dict[str, Any] = MANUAL) -> None:
        """Replace the filters; the connector has to be disabled."""
        self.client.update_connector_filters_sync_config(
            self.connector_id, filters={"sync": {"values": sync or {}}, "indexing": {"values": indexing}})

    async def start(self, share: str = SHARE, **create: Any) -> str:
        self.create(share, **create)
        return await self.enable()

    async def enable(self) -> str:
        """Enable and wait for the run it starts; ``refused`` when the product will not enable it."""
        try:
            return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        except PipeshubClientError as exc:
            logger.info("Enable refused: %s", exc)
            return "refused"

    async def refilter(self, sync: dict[str, Any] | None, indexing: dict[str, Any] = MANUAL) -> str:
        await self._wait_idle()
        self.client.toggle_sync(self.connector_id, enable=False)
        self.set_filters(sync=sync, indexing=indexing)
        return await self.enable()

    async def sync(self, *, full: bool = False) -> str:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    def _connector(self) -> dict[str, Any]:
        return self.client.get_connector(self.connector_id)

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(POLL_SEC)

    async def _run(self, trigger: Callable[[], Any]) -> str:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        trigger()
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(POLL_SEC)

    def remove_connector(self) -> None:
        if not self.connector_id or os.getenv("SMB_SIM_KEEP_CONNECTOR") == "1":
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                action()
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- the graph ------------------------------------------------------------------------------------

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        fields = ("externalRecordId", "recordName", "mimeType", "indexingStatus", "externalRevisionId", "version",
                  "externalParentId")
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            projection = ", ".join(f"{f}: r.{f}" for f in fields)
            rows = await self.graph.execute_query(
                f"FOR r IN records FILTER r.connectorId == @c AND r.isDeleted != true "
                f"RETURN {{id: r._key, {projection}}}", bind_vars=params)
        else:
            projection = ", ".join(f"r.{f} AS {f}" for f in fields)
            rows = await self.graph.client.execute_query(
                f"MATCH (r:Record {{connectorId: $c}}) WHERE coalesce(r.isDeleted, false) = false "
                f"RETURN r.id AS id, {projection}", params)
        return list(rows or [])

    async def by_external_id(self) -> dict[str, dict[str, Any]]:
        return {r["externalRecordId"]: r for r in await self.records()}

    async def differences(self, expected: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
        stored: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in await self.records():
            stored[record["externalRecordId"]].append(record)
        problems = [("MISSING", e) for e in expected.keys() - stored.keys()]
        problems += [("STALE", e) for e in stored.keys() - expected.keys()]
        problems += [("DUPLICATE", e) for e, rows in stored.items() if len(rows) > 1]
        for ext in expected.keys() & stored.keys():
            record = stored[ext][0]
            if (record["mimeType"] == FOLDER_MIME) != (expected[ext]["kind"] == "folder"):
                problems.append(("KIND", ext))
            parent = ext.rsplit("/", 1)[0]
            if (record["externalParentId"] or None) != (parent if parent != self.share else None):
                problems.append(("PARENT", f"{ext} -> {record['externalParentId']}"))
        return problems

    async def assert_matches(self, label: str, expected: dict[str, dict[str, Any]] | None = None) -> None:
        expected = self.sim.expected(self.share) if expected is None else expected
        problems = await self.differences(expected)
        assert not problems, (
            f"{label}: the graph differs from the share in {len(problems)} way(s) "
            f"({dict(Counter(p[0] for p in problems))}): {sorted(problems)[:25]}"
        )

    # ---- who opens what -------------------------------------------------------------------------------

    def admin(self) -> Any:
        """The org admin, shaped as the access probe wants a user."""
        self.client._ensure_access_token()
        return SimpleNamespace(base_url=self.client.base_url, headers=self.client._headers(),
                               timeout=self.client.timeout_seconds)

    async def assert_everyone(self, record_ids: list[str], users: dict[str, Any], *, can_open: bool,
                              label: str) -> None:
        opened = await self.who_opens(record_ids, users)
        allowed = (200,) if can_open else NO_ACCESS_STATUSES
        wrong = {key: code for key, code in opened.items() if code not in allowed}
        assert opened and not wrong, (
            f"{label}: {len(wrong)} of {len(opened)} (person, record) pairs "
            f"{'did not open' if can_open else 'still opened'}: {list(wrong.items())[:10]}")

    async def who_opens(self, record_ids: Iterable[str], users: dict[str, SecondUser]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        def status(user: SecondUser, record_id: str) -> int:
            for _ in range(30):
                code = record_access_status(user, record_id)
                if code not in (429, 502, 503):
                    break
                time.sleep(2)
            return code

        async def one(name: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (name, record_id), await asyncio.to_thread(status, user, record_id)

        return dict(await asyncio.gather(*(one(n, u, r) for r in record_ids for n, u in users.items())))


# ---- fixtures ------------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def smb_sim() -> SmbSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The SMB simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = SmbSim(url)
    try:
        sim.wait_applied()
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def smb_sim_people(smb_sim: SmbSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for each of the simulator people above. Kept after the session: a deleted email cannot
    join the org again."""
    pipeshub_client._ensure_access_token()
    people = smb_sim.people()
    return {str(i): source_user_account(pipeshub_client, people[i]["email"].lower(), f"SMB sim person {i}")
            for i in PEOPLE if people[i]["email"]}


@pytest_asyncio.fixture(loop_scope="session")
async def smb_world(
    smb_sim: SmbSim, pipeshub_client: PipeshubClient, graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[SmbSimWorld, None]:
    smb_sim.reset()
    world = SmbSimWorld(smb_sim, pipeshub_client, graph_provider)
    try:
        yield world
    finally:
        world.remove_connector()
        smb_sim.reset()
