# pyright: ignore-file

"""Dropbox against the connectors-simulator: a team the test owns, and who may read what.

The simulator answers Dropbox's API v2 (api and content hosts), its OAuth token endpoint and its temporary links.
The backend's ``DROPBOX_API_BASE_URL`` (app/sources/client/dropbox/endpoint.py) sends the Dropbox SDK's calls to it,
keeping the Host header (deployment/docker-compose/integration/docker-compose.integration.dropbox-sim.yml). This
process drives the simulator through its control API on the published port (``DROPBOX_SIM_URL``).

Each test loads a team, creates a connector for it (the simulator's OAuth app; the refresh token is exchanged at the
simulator and stored for the connector as the sign-in would), syncs, changes the team and syncs again. After a sync
the simulator's oracle (``/_sim/dropbox/expected``: Dropbox's sharing rules, docs/DROPBOX-SIMULATOR.md there) says
who may read each file and folder. Each of those people is a PipesHub account with the same email, logged in, and
opens every record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely
on). The PipesHub admin who creates the connector is probed too: the token is stored for the connector rather than
signed in through Dropbox's pages, so no PipesHub user is linked to the signed-in account, and the admin must read
nothing of a team connector and everything the account reads of a personal one (its creator's). The differences:

  LEAK          a person opens a record Dropbox does not let them read (a shared link they hold counts as a reader:
                the connector grants nothing for links, so link-only readers are never required)
  DENIED        Dropbox lets a person read an item, by a folder's membership, a group or a file share, but PipesHub
                refuses
  MISSING       an item a person with a PipesHub account may read, inside the sync's scope, has no live record
  STALE         a record someone can still open of an item that is deleted, or that nobody may read any more
  OUT_OF_SCOPE  a record someone can still open of an item the sync filters leave out
  ORPHAN        a live record of such an item that nobody can open
  DUPLICATE     two live records for one item
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
  SIM_UNMODELED the connector sent a request the simulator does not model, or the simulator answered off Dropbox's
                spec: the comparison would prove nothing
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from connectors.dropbox.sim_instances import (
    AFTER_LOAD,
    APP_KEY,
    APP_SECRET,
    EXTERNALS,
    MEMBERS,
    NO_ACCOUNT,
    REFRESH_TOKEN,
    base_team,
)
from helper.oauth_token_helper import authenticate_connector_with_refresh_token
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    log_in,
    source_user_account,
)
from helper.source_credentials import source_unavailable
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("dropbox-sim")

SIM_URL_ENV = "DROPBOX_SIM_URL"
CLIENT_ID_ENV, CLIENT_SECRET_ENV, REFRESH_TOKEN_ENV = (
    "DROPBOX_SIM_CLIENT_ID", "DROPBOX_SIM_CLIENT_SECRET", "DROPBOX_SIM_REFRESH_TOKEN")
SYNC_TIMEOUT_SEC = int(os.getenv("DROPBOX_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("DROPBOX_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
ADMIN = "admin"
# The whole suite takes about 90 min of pytest time on a busy stack; CI's connector shard runs the cases not marked
# ``long_case`` (13 of 33, about 17 min), and DROPBOX_SIM_ALL=1 (set for a dispatch of dropbox_sim) runs every case.
long_case = pytest.mark.skipif(os.getenv("DROPBOX_SIM_ALL", "") != "1",
                               reason="a long dropbox_sim case: set DROPBOX_SIM_ALL=1 to run it")


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(route: str, *, status: int | None = None, rate_limit: int | None = None, times: int | None = None,
          after: int = 0, **match: Any) -> dict[str, Any]:
    """A simulator fault rule on Dropbox API routes matching ``route`` (a regex over e.g. ``files/list_folder``):
    a plain ``status`` (5xx) or a 429 with ``rate_limit`` seconds of Retry-After, ``times`` times after ``after``
    matching calls."""
    effect = {"rate_limit": rate_limit} if rate_limit is not None else {"status": status or 503}
    rule: dict[str, Any] = {"route": route, "effect": effect, "after": after, **match}
    if times is not None:
        rule["times"] = times
    return rule


def is_orphan(problem: dict[str, Any]) -> bool:
    return problem["type"] == "ORPHAN"


def extension_filter(extensions: list[str], operator: str = "in") -> dict[str, Any]:
    return {"file_extensions": {"operator": operator, "type": "multiselect", "value": extensions}}


def date_filter(name: str, after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    """``name`` is ``modified`` or ``created``."""
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {name: {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}}


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it (429) or a proxy has a moment (502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {code}" in str(exc) for code in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


class DropboxSim:
    """The simulator's control API (``/_sim/...``, never faulted)."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    @property
    def token_url(self) -> str:
        return f"{self.base_url}/oauth2/token"

    def load(self, team: dict[str, Any], after_load: list[dict[str, Any]] | None = None,
             behaviours: dict[str, Any] | None = None) -> dict[str, str]:
        self.call("DELETE", "/_sim/dropbox/faults")
        self.call("DELETE", "/_sim/dropbox/behaviours")
        if behaviours:
            self.call("PUT", "/_sim/dropbox/behaviours", behaviours)
        result = self.call("PUT", "/_sim/dropbox/scenario", team)
        assert result.get("status") == "loaded", result
        if after_load:
            self.call("POST", "/_sim/dropbox/ops", after_load)
        return self.expected()["keys"]

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/dropbox/expected")

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        return self.call("POST", "/_sim/dropbox/ops", list(ops))["results"]

    def set_faults(self, *rules: dict[str, Any]) -> None:
        self.call("PUT", "/_sim/dropbox/faults", list(rules))

    def clear_faults(self) -> None:
        self.call("DELETE", "/_sim/dropbox/faults")

    def faults_fired(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/dropbox/faults/log") or []

    def problems(self) -> list[dict[str, Any]]:
        """Requests the simulator does not model, and answers off Dropbox's Stone spec: both must stay empty."""
        return (self.call("GET", "/_sim/dropbox/unmodeled") or []) + (self.call("GET", "/_sim/dropbox/spec-problems") or [])


class DropboxWorld:
    """One test's team, its connector, and the comparison between them."""

    def __init__(self, sim: DropboxSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.connector_id: str | None = None
        self.keys: dict[str, str] = {}
        self.probed: dict[str, SecondUser] = {}
        self.personal = False
        # Whose reading the PipesHub admin (the creator) stands for: a personal connector's account, else nobody's.
        self.admin_reads_as = ""
        self.last_report: dict[str, dict[str, int]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, team: dict[str, Any] | None = None, *, after_load: list[dict[str, Any]] | None = None,
                    sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    enable: bool = True, behaviours: dict[str, Any] | None = None) -> str | None:
        """Loads the team, creates a connector for it (manual indexing by default: these tests are about who sees
        what, and an indexing run per record would only slow them) and runs its first sync."""
        team = team or base_team()
        self.personal = team.get("kind") == "personal"
        self.keys = self.sim.load(team, AFTER_LOAD if after_load is None and team.get("team_folders") else after_load,
                                  behaviours)
        expected = self.sim.expected()
        member = next(m for m in expected["members"] if m["key"] == expected["oauth"]["member"])
        self.admin_reads_as = member["email"] if self.personal else ""
        emails = {m["email"] for m in expected["members"]} | {e["email"] for e in expected["externals"]}
        self.probed = {email: user for email, user in self.people.items() if email in emails or email == ADMIN}
        scope = "personal" if self.personal else "team"
        settings = dict(instance_name=f"Dropbox (it-dropbox) {uuid.uuid4().hex[:8]}", scope=scope,
                        config={"auth": {"clientId": APP_KEY, "clientSecret": APP_SECRET}}, auth_type="OAUTH")
        instance = patiently(lambda: self.client.create_connector(connector_type="Dropbox Personal", **settings)
                             if self.personal else self.client.create_connector(connector_type="Dropbox", **settings))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        # Filters first: saving them rewrites the connector's stored config.
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        os.environ.setdefault(CLIENT_ID_ENV, APP_KEY)
        os.environ.setdefault(CLIENT_SECRET_ENV, APP_SECRET)
        os.environ.setdefault(REFRESH_TOKEN_ENV, REFRESH_TOKEN)
        await authenticate_connector_with_refresh_token(
            connector_id=self.connector_id, refresh_token_env_var=REFRESH_TOKEN_ENV, token_url=self.sim.token_url,
            client_id_env_var=CLIENT_ID_ENV, client_secret_env_var=CLIENT_SECRET_ENV)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        values = dict(MANUAL_INDEXING if manual_indexing else AUTO_INDEXING)
        values.update(indexing or {})
        filters = {"sync": {"values": sync_filters or {}}, "indexing": {"values": values}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self) -> str | None:
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        stats = self.sim.call("GET", "/_sim/dropbox/stats")
        assert any(k != "oauth2/token" for k in stats.get("calls") or {}), (
            f"the connector never called the Dropbox simulator (sync outcome {outcome}, stats {str(stats)[:300]})")
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True,
                             indexing: dict[str, Any] | None = None) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome of
        the sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        try:
            self.sim.clear_faults()
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("DROPBOX_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s for inspection", self.connector_id)
            return
        if not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                patiently(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    def key(self, key: str) -> str:
        return str(self.keys[key])

    def email(self, key: str) -> str:
        return next(m["email"].lower() for m in MEMBERS if m["key"] == key)

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        result = self.sim.ops(*ops)
        self.keys = self.sim.expected()["keys"]
        return result

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _connector(self) -> dict[str, Any]:
        return patiently(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _ended_after(self, before: int) -> str | None:
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any], *, queued_retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded. A sync of this
        connector already queued is waited out and this one triggered after it."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not queued_retries:
                raise
            logger.info("A sync of %s was queued already; waiting for it", self.connector_id)
            await self._ended_after(before)
            return await self._run(trigger, queued_retries=queued_retries - 1)
        return await self._ended_after(before)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, recordName: r.recordName, isDeleted: r.isDeleted, "
                "indexingStatus: r.indexingStatus}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.recordName AS recordName, r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def record_of(self, key: str) -> dict[str, Any] | None:
        ext = self.key(key)
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    # ---- the comparison --------------------------------------------------------------------------------

    def _open(self, email: str, record_id: str) -> int:
        """The status of opening a record as ``email``; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            if email == ADMIN:
                headers = self.client._headers()
                url = f"{self.client.base_url}/api/v1/knowledgeBase/record/{record_id}"
                resp = requests.get(url, headers=headers, timeout=self.client.timeout_seconds)
            else:
                user = self.probed[email]
                resp = requests.get(f"{user.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=user.headers,
                                    timeout=user.timeout)
            status = resp.status_code
            if status == 401:
                if email == ADMIN:
                    self.client._ensure_access_token()
                else:
                    user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(email: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (email, record_id), await asyncio.to_thread(self._open, email, record_id)

        pairs = [(email, r["id"]) for r in records for email in self.probed]
        return dict(await asyncio.gather(*(one(*pair) for pair in pairs)))

    def _readers(self, item: dict[str, Any] | None, field: str = "readers") -> set[str]:
        """The probed people (``ADMIN`` for the connector's creator) Dropbox lets read an item, by sharing
        (``readers``) or only by a link they hold (``link_readers``). A personal connector is its creator's alone."""
        if item is None or item["deleted"]:
            return set()
        emails = {e.lower() for e in item[field]}
        if self.personal:
            return {ADMIN} if self.admin_reads_as in emails else set()
        return emails & set(self.probed)

    async def differences(self, in_scope: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every way PipesHub differs from Dropbox for the probed people. ``in_scope(item)`` is the sync filters' rule
        (an oracle item); without it everything is in scope."""
        expected = self.sim.expected()
        items = {i["id"]: i for i in expected["items"]}
        # A shared or team folder's own folder: a record group, not an item, though a connector may keep a record of
        # where it is mounted (the personal one does). Such a record is read by the folder's readers; none is required.
        roots = {n["folder_id"]: {"id": n["folder_id"], "key": f"nsroot:{n['key']}", "name": n["name"], "folder": True,
                                  "deleted": n["status"] != "active", "readers": n["readers"], "link_readers": []}
                 for n in expected["namespaces"] if n.get("folder_id")}

        def scoped(item: dict[str, Any]) -> bool:
            return in_scope is None or in_scope(item)

        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        for ext, item in items.items():
            if scoped(item) and self._readers(item) and ext not in by_external:
                problems.append({"type": "MISSING", "item": item["name"], "key": item["key"],
                                 "readers": sorted(self._readers(item))})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "item": recs[0]["recordName"], "id": ext})
        opened = await self._who_opens(records)
        for ext, recs in by_external.items():
            item = items.get(ext) or roots.get(ext)
            gone = item is None or item["deleted"] or not item["readers"]
            out = item is not None and not scoped(item)
            if not (gone or out):
                continue
            seen_by = sorted(e for r in recs for e in self.probed if opened[(e, r["id"])] == 200)
            kind = ("STALE" if gone else "OUT_OF_SCOPE") if seen_by else "ORPHAN"
            problems.append({"type": kind, "item": recs[0]["recordName"], "key": item and item["key"],
                             "opened_by": seen_by})
        report: dict[str, Counter] = {email: Counter(pipeshub=0) for email in self.probed}
        for record in records:
            item = items.get(record["externalRecordId"]) or roots.get(record["externalRecordId"])
            readers, link_readers = self._readers(item), self._readers(item, "link_readers")
            for email in self.probed:
                status = opened[(email, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": email, "item": record["recordName"],
                                     "status": status})
                    continue
                can_open = status == 200
                report[email]["pipeshub"] += can_open
                if can_open and email not in readers | link_readers:
                    problems.append({"type": "LEAK", "user": email, "item": record["recordName"],
                                     "key": item and item["key"]})
                elif email in readers and not can_open and scoped(item):
                    problems.append({"type": "DENIED", "user": email, "item": record["recordName"],
                                     "key": item["key"], "status": status})
        for email in self.probed:
            report[email]["oracle"] = sum(1 for i in items.values() if scoped(i) and email in self._readers(i))
            report[email]["link_only"] = sum(1 for i in items.values()
                                             if scoped(i) and email in self._readers(i, "link_readers"))
        self.last_report = {e.split("@")[0]: dict(c) for e, c in report.items()}
        problems += [{"type": "SIM_UNMODELED", **p} for p in self.sim.problems()]
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[dict[str, Any]], bool] | None = None,
                                    *, allow: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records Dropbox lets them read, and nothing is missing, stale or
        stored twice. ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / Dropbox oracle / link-only): %s", label, self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from Dropbox in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def dropbox_sim() -> DropboxSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Dropbox simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = DropboxSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def dropbox_sim_people(dropbox_sim: DropboxSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for every person of the team but sync and rex (who have none, on purpose), and the outside
    collaborator. Kept after the session, as the other simulator suites do: a deleted email cannot join the org
    again. ``ADMIN`` stands for the PipesHub admin, the connectors' creator (probed through ``pipeshub_client``)."""
    pipeshub_client._ensure_access_token()
    people = {m["email"].lower(): source_user_account(pipeshub_client, m["email"].lower(), m["name"])
              for m in MEMBERS if m["key"] not in NO_ACCOUNT}
    people.update({e["email"]: source_user_account(pipeshub_client, e["email"], e["name"]) for e in EXTERNALS})
    people[ADMIN] = None  # type: ignore[assignment]
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def dropbox_world(
    dropbox_sim: DropboxSim,
    dropbox_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[DropboxWorld, None]:
    world = DropboxWorld(dropbox_sim, pipeshub_client, graph_provider, dropbox_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
