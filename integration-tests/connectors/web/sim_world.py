# pyright: ignore-file

"""The RSS and Web connectors against the connectors-simulator: the sites, the people, and who opens what.

Both connectors read public web content and grant no per-record permissions, so the rule is the same for both:
every person of the organisation opens every record of a team connector, and only its creator opens the records
of a personal one. The simulator's oracle (``/_sim/<rss|web>/expected``) says which records a sync stores; this
module compares that set with the graph and then has each person open each record
(``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on).

Used by ``web_sim_test.py`` and ``connectors/rss/rss_sim_test.py``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from helper.record_access import record_access_status
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("web-sim")

SYNC_TIMEOUT_SEC = int(os.getenv("WEB_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
OPEN_CONCURRENCY = 6
TRANSIENT = (429, 502, 503, 504)
MANUAL = {"indexing": {"values": {"enable_manual_sync": {"operator": "is", "value": True, "type": "boolean"}}}}
RECORD_FIELDS = ("id", "externalRecordId", "recordName", "webUrl", "indexingStatus", "externalRevisionId",
                 "mimeType", "version", "sourceCreatedAtTimestamp", "isDeleted", "isInternal")


def retry(call: Callable[[], Any], attempts: int = 8) -> Any:
    """The suite shares one admin login with everything else on the stack, so a 429 or a gateway error is retried."""
    for attempt in range(attempts):
        try:
            return call()
        except (PipeshubClientError, requests.RequestException) as exc:
            if attempt == attempts - 1 or not any(str(code) in str(exc) for code in TRANSIENT):
                raise
            time.sleep(2 + attempt * 3)
    return None


class Sim:
    """A simulator's control API (``/_sim/...``), which is never faulted."""

    def __init__(self, name: str, base_url: str) -> None:
        self.name, self.base_url = name, base_url.rstrip("/")
        self._mine: list[str] = []

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = requests.request(method, f"{self.base_url}{path}", timeout=300, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def get(self, path: str, **params: Any) -> Any:
        return self.call("GET", f"/_sim/{self.name}{path}", params=params)

    def advance(self, **params: Any) -> Any:
        return self.call("POST", f"/_sim/{self.name}/clock/advance", params=params)

    def reset(self) -> None:
        self.call("POST", "/_sim/reset")

    def statuses(self) -> dict[str, int]:
        """HTTP statuses the sim answered since ``calls_reset``."""
        total: dict[str, int] = {}
        for endpoint in self.call("GET", "/_sim/calls")["endpoints"].values():
            for status, n in endpoint["by_status"].items():
                total[str(status)] = total.get(str(status), 0) + n
        return total

    def calls_reset(self) -> None:
        self.call("POST", "/_sim/calls/reset")

    # Fault rules live in one file simulators on a shared data volume all read, so only our own are added and removed.
    def fault(self, path_regex: str, code: int) -> None:
        config = self.call("GET", "/_sim/faults")
        rule = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code}}
        self.call("PUT", "/_sim/faults", json={"enabled": True, "rules": [*config["rules"], rule]})
        self._mine.append(path_regex)

    def clear_faults(self) -> None:
        """Remove our rules, failing when one never fired: such a test proves nothing."""
        mine, self._mine = self._mine, []
        if not mine:
            return
        log = self.call("GET", "/_sim/faults/log")
        rules = [r for r in self.call("GET", "/_sim/faults")["rules"] if r["match"]["path_regex"] not in mine]
        self.call("PUT", "/_sim/faults", json={"enabled": bool(rules), "rules": rules})
        entries = log if isinstance(log, list) else log.get("entries", [])
        unfired = [p for p in mine if not any(re.search(p, str(e.get("path", ""))) for e in entries)]
        assert not unfired, f"injected fault never fired: {unfired}"


class UserClient(PipeshubClient):
    """The product API as one signed-in person, to create and run that person's own (personal) connector."""

    def __init__(self, user: SecondUser) -> None:
        super().__init__(base_url=user.base_url, timeout_seconds=user.timeout)
        self._user = user

    def _ensure_access_token(self) -> None:
        return None

    def _headers(self, is_admin: bool = True) -> dict[str, str]:
        return self._user.headers


class SimWorld:
    """One test's connectors and the comparisons between them, the simulator and each person."""

    def __init__(self, client: PipeshubClient, graph: GraphProviderProtocol, people: dict[str, SecondUser]) -> None:
        self.client, self.graph, self.people = client, graph, people
        self.created: list[tuple[PipeshubClient, str]] = []
        self.owner: dict[str, PipeshubClient] = {}

    # ---- connectors -----------------------------------------------------------------------------------

    async def create(self, connector_type: str, sync: dict[str, Any], *, filters: dict[str, Any] | None = None,
                     scope: str = "team", as_user: SecondUser | None = None) -> str:
        client = UserClient(as_user) if as_user else self.client
        config = {"sync": sync, "filters": filters if filters is not None else MANUAL}
        instance = retry(lambda: client.create_connector(
            connector_type=connector_type, instance_name=f"{connector_type} (it-web-rss) {uuid.uuid4().hex[:8]}",
            scope=scope, config=config, auth_type="NONE",
        ))
        cid = instance.connector_id
        assert cid, "connector has no id"
        self.created.append((client, cid))
        self.owner[cid] = client
        await self._run(cid, lambda: client.toggle_sync(cid, enable=True))
        return cid

    def connector(self, cid: str) -> dict[str, Any]:
        return retry(lambda: self.owner[cid].get_connector(cid))

    async def _run(self, cid: str, trigger: Callable[[], Any]) -> str | None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self.connector(cid).get("status") in running:
            assert time.monotonic() < deadline, f"connector {cid} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)
        before = self.connector(cid).get("lastSyncFinishedAtTimestamp") or 0
        retry(trigger)
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self.connector(cid)
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", cid, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            assert time.monotonic() < deadline, f"no sync of connector {cid} ended within {SYNC_TIMEOUT_SEC}s"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, cid: str, *, full: bool = False) -> str | None:
        return await self._run(cid, lambda: self.owner[cid].resync_connector(cid, full_sync=full))

    async def reconfigure(self, cid: str, *, sync: dict[str, Any] | None = None,
                          filters: dict[str, Any] | None = None) -> str | None:
        """Change settings the way the UI does (off, save, on); turning it on runs a sync."""
        client = self.owner[cid]
        retry(lambda: client.toggle_sync(cid, enable=False))
        retry(lambda: client.update_connector_filters_sync_config(cid, filters=filters, sync=sync))
        return await self._run(cid, lambda: client.toggle_sync(cid, enable=True))

    def remove_all(self) -> None:
        if os.getenv("WEB_SIM_KEEP_CONNECTOR") == "1":
            return
        for client, cid in self.created:
            for action in (lambda c=client, i=cid: c.toggle_sync(i, enable=False),
                           lambda c=client, i=cid: c.delete_connector(i)):
                try:
                    retry(action)
                except (PipeshubClientError, requests.RequestException):
                    logger.exception("Teardown of connector %s failed", cid)

    # ---- the graph ------------------------------------------------------------------------------------

    async def records(self, cid: str) -> dict[str, dict[str, Any]]:
        """Live records by external id. Two live records of one id fail here."""
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            body = ", ".join(f"{f}: r.{f}" for f in RECORD_FIELDS[1:])
            rows = await self.graph.execute_query(
                f"FOR r IN records FILTER r.connectorId == @c RETURN {{id: r._key, {body}}}", bind_vars={"c": cid})
        else:
            body = ", ".join(f"r.{f} AS {f}" for f in RECORD_FIELDS)
            rows = await self.graph.client.execute_query(
                f"MATCH (r:Record {{connectorId: $c}}) RETURN {body}", {"c": cid})
        live = [r for r in rows or [] if not r.get("isDeleted")]
        out = {r["externalRecordId"]: r for r in live}
        assert len(out) == len(live), f"DUPLICATE records: {len(live)} live records for {len(out)} external ids"
        return out

    async def groups(self, cid: str) -> dict[str, str]:
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR g IN recordGroups FILTER g.connectorId == @c RETURN {id: g.externalGroupId, name: g.groupName}",
                bind_vars={"c": cid})
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (g:RecordGroup {connectorId: $c}) RETURN g.externalGroupId AS id, g.groupName AS name",
                {"c": cid})
        return {r["id"]: r["name"] for r in rows or []}

    # ---- people ---------------------------------------------------------------------------------------

    async def statuses(self, record_ids: Iterable[str], who: dict[str, SecondUser]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(name: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                for attempt in range(6):
                    status = await asyncio.to_thread(record_access_status, user, record_id)
                    if status not in TRANSIENT:
                        break
                    await asyncio.sleep(2 + attempt * 3)
                return (name, record_id), status

        return dict(await asyncio.gather(*(one(n, u, r) for r in record_ids for n, u in who.items())))

    async def assert_access(self, record_ids: Iterable[str], *, allowed: Iterable[str],
                            who: dict[str, SecondUser] | None = None, label: str = "") -> None:
        """Every person in ``allowed`` opens every record; everyone else is refused every one."""
        who = who or self.people
        ids, allowed = list(record_ids), set(allowed)
        assert ids, f"{label}: no records to open"
        got = await self.statuses(ids, who)
        unsettled = {k: s for k, s in got.items() if s != 200 and s not in NO_ACCESS_STATUSES}
        leak = [k for k, s in got.items() if s == 200 and k[0] not in allowed]
        denied = [k for k, s in got.items() if s in NO_ACCESS_STATUSES and k[0] in allowed]
        logger.info("%s: %d people x %d records, %d allowed people, LEAK %d DENIED %d UNSETTLED %d",
                    label, len(who), len(ids), len(allowed & set(who)), len(leak), len(denied), len(unsettled))
        assert not (leak or denied or unsettled), (
            f"{label}: LEAK {len(leak)} {leak[:5]} DENIED {len(denied)} {denied[:5]} "
            f"UNSETTLED {len(unsettled)} {list(unsettled.items())[:5]}")

    async def assert_refused(self, record_ids: Iterable[str], label: str) -> None:
        """Records that are gone open for nobody."""
        await self.assert_access(record_ids, allowed=(), label=label)


def assert_same_ids(expected: Iterable[str], got: Iterable[str], label: str) -> None:
    expected, got = set(expected), set(got)
    missing, extra = sorted(expected - got), sorted(got - expected)
    logger.info("%s: expected %d, got %d, MISSING %d, EXTRA %d", label, len(expected), len(got),
                len(missing), len(extra))
    assert not (missing or extra), (
        f"{label}: MISSING {len(missing)} {missing[:10]} EXTRA {len(extra)} {extra[:10]}")


# ---- fixtures --------------------------------------------------------------------------------------------


def _sim(name: str, env: str, health: str = "/_sim/health") -> Sim:
    url = os.getenv(env, "").strip()
    if not url:
        source_unavailable(f"The {name} simulator this suite syncs from is not configured.", secrets=[env])
    sim = Sim(name, url)
    try:
        sim.call("GET", health)
    except requests.RequestException as exc:
        pytest.fail(f"{env}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture
def web_sim() -> Any:
    sim = _sim("web", "WEB_SIM_URL")
    sim.reset()
    yield sim
    sim.clear_faults()
    sim.reset()


@pytest.fixture
def rss_sim() -> Any:
    sim = _sim("rss", "RSS_SIM_URL")
    sim.reset()
    yield sim
    sim.clear_faults()
    sim.reset()


@pytest.fixture(scope="session")
def web_sim_people(pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """The admin and 13 ordinary accounts. Kept after the session: a deleted email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    people = {
        f"p{i:02d}": retry(lambda i=i: source_user_account(
            pipeshub_client, f"websim-it-{i:02d}@simcorp.example.com", f"Web sim person {i:02d}"))
        for i in range(1, 14)
    }
    admin = SecondUser(user_id="", graph_id="", email="admin", token="", base_url=pipeshub_client.base_url,
                       timeout=pipeshub_client.timeout_seconds)
    people["admin"] = _AdminUser(admin, pipeshub_client)
    return people


class _AdminUser(SecondUser):
    """The admin as one more person; the client refreshes its token."""

    def __init__(self, base: SecondUser, client: PipeshubClient) -> None:
        super().__init__(**base.__dict__)
        self._client = client

    @property
    def headers(self) -> dict[str, str]:
        return self._client._headers()


@pytest_asyncio.fixture(loop_scope="session")
async def sim_world(
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
    web_sim_people: dict[str, SecondUser],
) -> AsyncGenerator[SimWorld, None]:
    world = SimWorld(pipeshub_client, graph_provider, web_sim_people)
    try:
        yield world
    finally:
        world.remove_all()
