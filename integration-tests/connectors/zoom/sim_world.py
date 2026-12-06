# pyright: ignore-file

"""Zoom against the connectors-simulator: an account the test owns, and who may open which meeting.

The simulator answers Zoom's API v2 (api.zoom.us), its OAuth pages (zoom.us/oauth) and its transcript downloads. The
connector calls those fixed hosts over HTTPS and PipesHub gives it no endpoint setting, so the stack puts a TLS front
under Zoom's names in front of the simulator and the PipesHub container trusts the run's CA
(deployment/docker-compose/integration/docker-compose.integration.zoom-sim.yml). This process drives the simulator
through its control API on the published port (``ZOOM_SIM_URL``), and signs the connector in the way a person does:
PipesHub's authorize URL, the simulator's consent page (on the published port), PipesHub's OAuth callback.

Each test loads an account, creates a connector for it, syncs, changes the account and syncs again. After a sync the
simulator's oracle (``/_sim/zoom/expected``, from the account's rows alone) lists every meeting held and who may read
it under the connector's rule: the host owns it, and the alternative hosts, the participants with an address and the
invitees read it. A meeting is in the sync's scope when Zoom's report lists it (two or more unique participants),
its host is an active user and it is no older than the connector's 180 days. Each probed person is a PipesHub account
with the same email, logged in, and opens every record of the connector (``GET /api/v1/knowledgeBase/record/:id``,
the access check search and chat rely on). PipesHub opens a team connector's records only to people linked to it
(the connector links the account's active users; the admin who created it is linked to the account it signs in as),
so a person expects a meeting when the rule names them and they are linked. The differences:

  LEAK          a person opens a record they should not
  DENIED        a linked person the rule names cannot open the record
  MISSING       a meeting in the sync's scope has no live record
  STALE         a record someone can still open of a meeting outside the sync's scope
  ORPHAN        a live record of such a meeting that nobody can open
  DUPLICATE     two live records for one meeting UUID
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
  SIM_UNMODELED the connector sent a request the simulator does not model: the comparison would prove nothing
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

from connectors.zoom.sim_instances import PEOPLE, SYNC_ACCOUNT, base_account, email
from helper.clients.connectors_client import ConnectorOAuthConfigsClient
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    log_in,
    source_user_account,
)
from helper.source_credentials import source_unavailable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("zoom-sim")

CONNECTOR_TYPE = "Zoom"
SIM_URL_ENV = "ZOOM_SIM_URL"
# The simulator's OAuth app (connsim.sources.zoom.model.Account.load_scenario): fixed test values, not credentials.
CLIENT_ID, CLIENT_SECRET = "zoom-sim-client", "zoom-sim-secret"
SYNC_TIMEOUT_SEC = int(os.getenv("ZOOM_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("ZOOM_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
# The connector reads the last 180 days (ZOOM_REPORT_MAX_HISTORY_DAYS); the simulator lets the report reach 183.
WINDOW_DAYS = 180
# Zoom's API paths: injected faults match only these, so a simulator sharing its fault file with others faults no
# one else's routes.
ZOOM_PATHS = r"^/v2/"
FAULT_TAG = "zoom_sim suite fault"
NOT_INDEXED = "AUTO_INDEX_OFF"
ADMIN = "admin"


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule on a Zoom API path: matching requests answer ``code`` in Zoom's error body."""
    assert path_regex.startswith(ZOOM_PATHS), f"fault only Zoom's own paths ({ZOOM_PATHS}): {path_regex}"
    rule: dict[str, Any] = {"match": {"path_regex": path_regex},
                            "effect": {"type": "status", "code": code, "message": FAULT_TAG}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it or a proxy hiccups (429, 502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


class ZoomSim:
    """The simulator's control API (``/_sim/...``, never faulted) and its consent page."""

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
        return resp.json() if resp.content else None

    def load(self, account: dict[str, Any], behaviours: dict[str, Any] | None = None) -> dict[str, Any]:
        self.clear_faults()
        self.call("DELETE", "/_sim/zoom/behaviours")
        if behaviours:
            self.call("PUT", "/_sim/zoom/behaviours", behaviours)
        self.call("PUT", "/_sim/zoom/scenario", account)
        self.call("POST", "/_sim/zoom/stats/reset")
        return self.expected()

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/zoom/expected")

    def ops(self, *ops: dict[str, Any]) -> list[dict[str, Any]]:
        return self.call("POST", "/_sim/zoom/ops", list(ops))["results"]

    def stats(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/zoom/stats")

    def transcript(self, key: str) -> str:
        resp = self.http.get(f"{self.base_url}/_sim/zoom/content/{key}", timeout=self.timeout)
        resp.raise_for_status()
        return resp.text

    def consent(self, authorize_url: str) -> dict[str, str]:
        """The person approves the sign-in on Zoom's authorise page; returns the redirect's query (code, state)."""
        query = urlsplit(authorize_url).query
        resp = self.http.get(f"{self.base_url}/oauth/authorize?{query}", allow_redirects=False, timeout=self.timeout)
        assert resp.status_code in (301, 302, 303, 307), f"the consent page answered {resp.status_code}: {resp.text[:300]}"
        return {k: v[0] for k, v in parse_qs(urlsplit(resp.headers["location"]).query).items()}

    # ---- faults: the fault file may be shared with other simulators, so only this suite's rules are touched ----

    def _others(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        current = self.call("GET", "/_sim/faults")
        rules = current.get("rules") or []
        return current, [r for r in rules if (r.get("effect") or {}).get("message") != FAULT_TAG]

    def set_faults(self, *rules: dict[str, Any]) -> None:
        self._armed_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        _, others = self._others()
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": others + list(rules)})

    def clear_faults(self) -> None:
        current, others = self._others()
        if len(others) != len(current.get("rules") or []):
            self.call("PUT", "/_sim/faults", {"enabled": bool(current.get("enabled")) and bool(others), "rules": others})

    def faults_fired(self) -> list[dict[str, Any]]:
        """The faults served on Zoom's paths since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if str(e.get("path", "")).startswith("/v2/") and str(e.get("at", "")) >= self._armed_at]


class ZoomWorld:
    """One test's account, its connector, and the comparison between them."""

    def __init__(self, sim: ZoomSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser], oauth_config_id: str) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.oauth_config_id = oauth_config_id
        self.connector_id: str | None = None
        self.expected: dict[str, Any] = {}
        # People the connector has linked: the account's active users at some sync (it never unlinks: Zoom lists
        # active users only), and the admin through the account the connector signs in as.
        self.linked: set[str] = set()
        self.last_report: dict[str, dict[str, int]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, account: dict[str, Any] | None = None, *, behaviours: dict[str, Any] | None = None,
                    manual_indexing: bool = True, index_meetings: bool = True, enable: bool = True) -> str | None:
        """Loads the account (its clock an hour ago: the connector reads the wall clock's last 180 days), creates a
        connector signed in to it (manual indexing by default: these tests are about who sees what) and runs its
        first sync."""
        now = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.expected = self.sim.load(account or base_account(now), behaviours)
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Zoom (it-zoom) {uuid.uuid4().hex[:8]}", scope="team",
            config={"auth": {"oauthConfigId": self.oauth_config_id}}, auth_type="OAUTH",
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.set_filters(manual_indexing=manual_indexing, index_meetings=index_meetings)
        self.sign_in()
        if not enable:
            return None
        return await self.enable()

    def sign_in(self) -> None:
        """PipesHub's authorize URL, the simulator's consent, PipesHub's callback: the connector holds the tokens."""
        resp = self.client.request("GET", f"/api/v1/connectors/{self.connector_id}/oauth/authorize")
        assert resp.status_code == 200, f"authorize answered HTTP {resp.status_code}: {resp.text[:300]}"
        url = resp.json().get("authorizationUrl") or ""
        assert url.startswith("https://zoom.us/oauth/authorize"), f"unexpected authorize URL: {url[:120]}"
        reply = self.sim.consent(url)
        assert reply.get("code"), f"the consent page gave no code: {reply}"
        resp = self.client.request("GET", "/api/v1/connectors/oauth/callback",
                                   params={"code": reply["code"], "state": reply.get("state", "")})
        assert resp.status_code == 200 and resp.json().get("success") is not False, (
            f"the OAuth callback answered HTTP {resp.status_code}: {resp.text[:300]}")

    def set_filters(self, *, manual_indexing: bool = True, index_meetings: bool = True) -> None:
        """Indexing filters (the connector has no sync filters); the connector must be off unless never enabled."""
        values = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": manual_indexing},
                  "meetings": {"operator": "is", "type": "boolean", "value": index_meetings}}
        filters = {"sync": {"values": {}}, "indexing": {"values": values}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self, *, check: bool = True) -> str | None:
        """Turns the connector on and waits for its first sync; ``check``: it must have listed a meeting report."""
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        assert not check or self.sim.stats()["calls"].get("reportMeetings"), (
            f"the connector never listed a meeting report from the simulator (sync outcome {outcome})")
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, *, manual_indexing: bool = True, index_meetings: bool = True) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome
        of the sync that follows."""
        await self.disable()
        self.set_filters(manual_indexing=manual_indexing, index_meetings=index_meetings)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        try:
            self.sim.clear_faults()
            self.sim.call("DELETE", "/_sim/zoom/behaviours")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("ZOOM_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s for inspection", self.connector_id)
            return
        if not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                action()
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[dict[str, Any]]:
        result = self.sim.ops(*ops)
        self.expected = self.sim.expected()
        return result

    def meeting(self, key: str) -> dict[str, Any]:
        return next(m for m in self.sim.expected()["meetings"] if m["key"] == key)

    def user_id(self, key: str) -> str:
        return self.sim.expected()["keys"][key]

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
        connector the platform queued already is waited out first, so the run asked for is the one that ends last."""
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
        outcome = await self._ended_after(before)
        self.expected = self.sim.expected()
        self.linked |= {u["email"] for u in self.expected["users"] if u["status"] == "active"}
        return outcome

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c LET m = DOCUMENT(CONCAT('meetings/', r._key)) "
                "RETURN {id: r._key, externalRecordId: r.externalRecordId, recordName: r.recordName, "
                "isDeleted: r.isDeleted, indexingStatus: r.indexingStatus, recordingUrl: m.recordingUrl}",
                bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) OPTIONAL MATCH (r)-[:IS_OF_TYPE]->(m:Meeting) "
                "RETURN r.id AS id, r.externalRecordId AS externalRecordId, r.recordName AS recordName, "
                "r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, m.recordingUrl AS recordingUrl", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def record_of(self, key: str) -> dict[str, Any] | None:
        ext = self.meeting(key)["uuid"]
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    def stream_blocks(self, record_id: str, who: str = ADMIN) -> dict[str, str]:
        """The record's content as a reader streams it (the admin by default): block group name -> its text."""
        if who == ADMIN:
            raw = b"".join(self.client.stream_record(record_id).iter_content(65536))
        else:
            user = self.people[who]
            resp = requests.get(f"{user.base_url}/api/v1/knowledgeBase/stream/record/{record_id}",
                                headers=user.headers, timeout=user.timeout)
            resp.raise_for_status()
            raw = resp.content
        body = json.loads(raw.decode("utf-8"))
        return {g.get("name"): g.get("data") or "" for g in body.get("block_groups") or []}

    # ---- the comparison --------------------------------------------------------------------------------

    @staticmethod
    def in_window(m: dict[str, Any]) -> bool:
        return m["synced"] and m["age_days"] <= WINDOW_DAYS

    def _open(self, who: str, record_id: str) -> int:
        """The status of opening a record as a probed person (or the admin); a rate limit is waited out and an
        expired login renewed."""
        status = 0
        for attempt in range(8):
            if who == ADMIN:
                resp = self.client.request("GET", f"/api/v1/knowledgeBase/record/{record_id}")
            else:
                user = self.people[who]
                resp = requests.get(f"{user.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=user.headers,
                                    timeout=user.timeout)
            status = resp.status_code
            if status == 401 and who != ADMIN:
                user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    def probes(self) -> list[str]:
        return [ADMIN, *self.people]

    def as_source(self, who: str) -> str:
        """The address a probe is in Zoom: the admin is the account the connector signs in as."""
        return email(SYNC_ACCOUNT) if who == ADMIN else who

    def may_open(self, who: str, m: dict[str, Any] | None, in_scope: Callable[[dict[str, Any]], bool]) -> bool:
        src = self.as_source(who)
        return m is not None and in_scope(m) and src in m["access"] and src in self.linked

    async def _who_opens(self, records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(who: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (who, record_id), await asyncio.to_thread(self._open, who, record_id)

        return dict(await asyncio.gather(*(one(who, r["id"]) for r in records for who in self.probes())))

    async def differences(self, in_scope: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every way PipesHub differs from Zoom for the probed people. ``in_scope(meeting)`` narrows the oracle's
        scope; without it the scope is the oracle's synced meetings within the connector's window."""
        expected = self.sim.expected()
        meetings = {m["uuid"]: m for m in expected["meetings"]}

        def scoped(m: dict[str, Any]) -> bool:
            return self.in_window(m) and (in_scope is None or in_scope(m))

        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        for ext, m in meetings.items():
            if scoped(m) and ext not in by_external:
                problems.append({"type": "MISSING", "meeting": m["key"], "topic": m["topic"]})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "meeting": recs[0]["recordName"], "id": ext})
        opened = await self._who_opens(records)
        for ext, recs in by_external.items():
            m = meetings.get(ext)
            if m is not None and scoped(m):
                continue
            seen_by = sorted(w for r in recs for w in self.probes() if opened[(w, r["id"])] == 200)
            problems.append({"type": "STALE" if seen_by else "ORPHAN", "meeting": m["key"] if m else ext,
                             "record": recs[0]["recordName"], "opened_by": seen_by})
        report: dict[str, Counter] = {who: Counter(pipeshub=0, oracle=0) for who in self.probes()}
        for record in records:
            m = meetings.get(record["externalRecordId"])
            for who in self.probes():
                status = opened[(who, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": who, "meeting": record["recordName"],
                                     "status": status})
                    continue
                can_open, may = status == 200, self.may_open(who, m, scoped)
                report[who]["pipeshub"] += can_open
                if can_open and not may and m is not None and scoped(m):
                    problems.append({"type": "LEAK", "user": who, "meeting": m["key"]})
                elif may and not can_open:
                    problems.append({"type": "DENIED", "user": who, "meeting": m["key"], "status": status})
        for who in self.probes():
            report[who]["oracle"] = sum(1 for m in meetings.values() if self.may_open(who, m, scoped))
        self.last_report = {w.split("@")[0]: dict(c) for w, c in report.items()}
        problems += [{"type": "SIM_UNMODELED", **e} for e in self.sim.call("GET", "/_sim/zoom/unmodeled") or []]
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[dict[str, Any]], bool] | None = None,
                                    *, allow: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every probed person opens exactly the meetings Zoom names them on, and nothing is missing, stale or stored
        twice. ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / oracle): %s", label, self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from Zoom in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def zoom_sim() -> ZoomSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Zoom simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = ZoomSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def zoom_sim_people(zoom_sim: ZoomSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for every person of the account but the sync account, and for the external guest. Kept
    after the session, as the other simulator suites do: a deleted email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    return {email(k): source_user_account(pipeshub_client, email(k), f"Zoom IT {k.title()}") for k in PEOPLE}


@pytest.fixture(scope="session")
def zoom_oauth_config(pipeshub_client: PipeshubClient) -> Any:
    """The suite's OAuth app in PipesHub, holding the simulator's client id and secret; deleted at the end."""
    api = ConnectorOAuthConfigsClient(pipeshub_client)
    resp = api.create_config(CONNECTOR_TYPE, {"oauthInstanceName": f"zoom-it-{uuid.uuid4().hex[:8]}",
                                              "config": {"clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET}})
    assert resp.status_code in (200, 201), f"creating the Zoom OAuth app answered HTTP {resp.status_code}: {resp.text[:300]}"
    oauth = resp.json().get("oauthConfig") or {}
    config_id = str(oauth.get("_id") or oauth.get("id") or "")
    assert config_id, "creating the Zoom OAuth app returned no id"
    try:
        yield config_id
    finally:
        resp = api.delete_config(CONNECTOR_TYPE, config_id)
        if resp.status_code >= 300:
            logger.warning("Deleting the Zoom test OAuth app answered HTTP %s", resp.status_code)


@pytest_asyncio.fixture(loop_scope="session")
async def zoom_world(
    zoom_sim: ZoomSim,
    zoom_sim_people: dict[str, SecondUser],
    zoom_oauth_config: str,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[ZoomWorld, None]:
    world = ZoomWorld(zoom_sim, pipeshub_client, graph_provider, zoom_sim_people, zoom_oauth_config)
    try:
        yield world
    finally:
        world.remove_connector()
