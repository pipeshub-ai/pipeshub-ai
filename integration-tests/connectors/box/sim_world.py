# pyright: ignore-file

"""Box against the connectors-simulator: an enterprise the test owns, and who may read what.

The simulator answers Box's API v2.0, its OAuth token endpoint and its download hosts. The Box SDK calls Box's fixed
hosts over HTTPS and PipesHub gives it no endpoint setting, so the stack puts a TLS front under Box's names in front
of the simulator and the PipesHub container trusts the run's CA
(deployment/docker-compose/integration/docker-compose.integration.box-sim.yml). This process drives the simulator
through its control API on the published port (``BOX_SIM_URL``).

Each test loads an enterprise, creates a connector for it, syncs, changes the enterprise and syncs again. After a
sync the simulator's oracle (``/_sim/box/expected``: Box's own access rules, checked against a recording of a live
Box) says who may read each file and folder. Each of those people is a PipesHub account with the same email,
logged in, and opens every record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the access check
search and chat rely on). The differences:

  LEAK          a person opens a record Box does not let them read (a company link counts as a reader: Box lets
                every member of the enterprise holding the link open it, though the connector grants nothing for
                links, by design, so link-only readers are never required)
  DENIED        Box lets a person read an item, by ownership, a collaboration or a group, but PipesHub refuses
  MISSING       an item a person with a PipesHub account may read, inside the sync's scope, has no live record
  STALE         a record someone can still open of an item that is trashed or gone
  OUT_OF_SCOPE  a record someone can still open of an item the sync filters leave out
  ORPHAN        a live record of such an item that nobody can open: a full sync takes the grants off what it did
                not see (app/services/graph_db/common/full_sync_unlink.py) but keeps the record
  DUPLICATE     two live records for one item
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
  SIM_UNMODELED the connector sent a request the simulator does not model: the comparison would prove nothing
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from connectors.box.sim_instances import NO_ACCOUNT, USERS, base_enterprise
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

logger = logging.getLogger("box-sim")

CONNECTOR_TYPE = "Box"
SIM_URL_ENV = "BOX_SIM_URL"
CLIENT_ID, CLIENT_SECRET, ENTERPRISE_ID = "box-client", "box-secret", "9000001"
SYNC_TIMEOUT_SEC = int(os.getenv("BOX_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("BOX_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
# Box's API paths: injected faults match only these, so a simulator sharing its fault file with others (one data
# directory) faults no one else's routes.
BOX_PATHS = r"^/2\.0/"
# The message of this suite's faults, by which it tells its rules from other suites' in a shared fault file.
FAULT_TAG = "box_sim suite fault"
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
# Box ids of the sync account and the app user never sign in to PipesHub.
NOT_PEOPLE = ("service", "app")


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule on a Box API path: matching requests answer ``code`` in Box's error body (a 429 with
    Retry-After)."""
    assert path_regex.startswith(BOX_PATHS), f"fault only Box's own paths ({BOX_PATHS}): {path_regex}"
    rule: dict[str, Any] = {"match": {"path_regex": path_regex},
                            "effect": {"type": "status", "code": code, "message": FAULT_TAG}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def is_orphan(problem: dict[str, Any]) -> bool:
    """A record kept for an item that is gone or out of scope, that nobody can open (see ORPHAN above)."""
    return problem["type"] == "ORPHAN"


def list_filter(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": values}


def date_filter(after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it (429)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if "HTTP 429" not in str(exc) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


class BoxSim:
    """The simulator's control API (``/_sim/...``, never faulted) and, for reading item dates, its Box API."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()
        self._armed_at = ""

    def call(self, method: str, path: str, body: object = None) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def load(self, enterprise: dict[str, Any]) -> dict[str, str]:
        self.clear_faults()
        # Box's dates are now's: the date filters compare them with the wall clock's.
        doc = {"now": int(time.time() * 1000) - 86_400_000, **enterprise}
        result = self.call("PUT", "/_sim/box/scenario", doc)
        assert result.get("status") == "loaded", result
        self.call("POST", "/_sim/calls/reset")
        return self.expected()["keys"]

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/box/expected?items=1")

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
        """The faults served on Box's paths since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if str(e.get("path", "")).startswith("/2.0/") and str(e.get("at", "")) >= self._armed_at]

    # ---- Box API, as the enterprise's service account ----

    def item_info(self, item_id: str, kind: str = "file") -> dict[str, Any]:
        token = self.http.post(f"{self.base_url}/oauth2/token", data={
            "grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "box_subject_type": "enterprise", "box_subject_id": ENTERPRISE_ID}, timeout=self.timeout).json()["access_token"]
        expected = self.expected()
        owner = next(i["owner"] for i in expected["items"] if i["id"] == item_id)
        resp = self.http.get(f"{self.base_url}/2.0/{kind}s/{item_id}", params={"fields": "created_at,modified_at,name"},
                             headers={"Authorization": f"Bearer {token}", "As-User": owner}, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()


class BoxWorld:
    """One test's enterprise, its connector, and the comparison between them."""

    def __init__(self, sim: BoxSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.connector_id: str | None = None
        self.keys: dict[str, str] = {}
        self.probed: dict[str, SecondUser] = {}
        self.last_report: dict[str, dict[str, int]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, enterprise: dict[str, Any] | None = None, *, sync_filters: dict[str, Any] | None = None,
                    manual_indexing: bool = True, enable: bool = True) -> str | None:
        """Loads the enterprise, creates a connector for it (manual indexing by default: these tests are about who
        sees what, and an indexing run per record would only slow them) and runs its first sync."""
        self.keys = self.sim.load(enterprise or base_enterprise())
        logins = {u["login"].lower() for u in self.sim.expected()["users"]}
        self.probed = {email: user for email, user in self.people.items() if email in logins}
        config = {"auth": {"authType": "API_TOKEN", "clientId": CLIENT_ID, "clientSecret": CLIENT_SECRET,
                           "enterpriseId": ENTERPRISE_ID}}
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Box (it-box) {uuid.uuid4().hex[:8]}",
            scope="team", config=config, auth_type="API_TOKEN",
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        filters = {"sync": {"values": sync_filters or {}},
                   "indexing": {"values": MANUAL_INDEXING if manual_indexing else AUTO_INDEXING}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self) -> str | None:
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        calls = self.sim.call("GET", "/_sim/calls")
        assert any("/2.0/" in str(k) for k in (calls.get("endpoints") or calls)), (
            f"the connector never called the Box simulator (sync outcome {outcome}, calls {str(calls)[:300]})")
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome of
        the sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        try:
            self.sim.clear_faults()
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("BOX_SIM_KEEP_CONNECTOR") == "1":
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

    def key(self, key: str) -> str:
        return str(self.keys[key])

    def login_of(self, key: str) -> str:
        return next(u["login"].lower() for u in USERS if u["key"] == key)

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        result = self.sim.call("POST", "/_sim/box/ops", list(ops))
        self.keys = self.sim.expected()["keys"]
        return result["results"]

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
        """Trigger a run and wait for the product to record its end; return the outcome it recorded. When the platform
        has a sync of this connector queued already (its reaper re-issues declined ones), that one is waited out and
        this one triggered after it, so the run asked for (full or not) is the one that ends last."""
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

    def _open(self, user: SecondUser, record_id: str) -> int:
        """The status of opening a record as ``user``; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            resp = requests.get(f"{user.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=user.headers,
                                timeout=user.timeout)
            status = resp.status_code
            if status == 401:
                user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(email: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (email, record_id), await asyncio.to_thread(self._open, user, record_id)

        pairs = [(email, user, r["id"]) for r in records for email, user in self.probed.items()]
        return dict(await asyncio.gather(*(one(*pair) for pair in pairs)))

    async def differences(self, in_scope: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every way PipesHub differs from Box for the probed people. ``in_scope(item)`` is the sync filters' rule
        (an oracle item); without it everything is in scope."""
        expected = self.sim.expected()
        login = {u["id"]: u["login"].lower() for u in expected["users"]}
        items = {i["id"]: i for i in expected["items"]}

        def scoped(item: dict[str, Any]) -> bool:
            return in_scope is None or in_scope(item)

        def strict(item: dict[str, Any]) -> set[str]:
            return {login[u] for u, why in item["reasons"].items() if why != "link" and u in login}

        def by_link(item: dict[str, Any]) -> set[str]:
            return {login[u] for u, why in item["reasons"].items() if why == "link" and u in login}

        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        for ext, item in items.items():
            if not item["trashed"] and scoped(item) and strict(item) & set(self.probed) and ext not in by_external:
                problems.append({"type": "MISSING", "item": item["name"], "id": ext})
        for ext, recs in by_external.items():
            item = items.get(ext)
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "item": recs[0]["recordName"], "id": ext})
        opened = await self._who_opens(records)
        for ext, recs in by_external.items():
            item = items.get(ext)
            gone, out = item is None or item["trashed"], item is not None and not scoped(item)
            if not (gone or out):
                continue
            seen_by = sorted(e for r in recs for e in self.probed if opened[(e, r["id"])] == 200)
            kind = ("STALE" if gone else "OUT_OF_SCOPE") if seen_by else "ORPHAN"
            problems.append({"type": kind, "item": recs[0]["recordName"], "id": ext, "opened_by": seen_by,
                             "why": "gone" if gone else "out of scope"})
        report: dict[str, Counter] = {email: Counter(pipeshub=0) for email in self.probed}
        for record in records:
            item = items.get(record["externalRecordId"])
            readers = strict(item) if item and not item["trashed"] else set()
            link_readers = by_link(item) if item and not item["trashed"] else set()
            for email in self.probed:
                status = opened[(email, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": email, "item": record["recordName"], "status": status})
                    continue
                can_open = status == 200
                report[email]["pipeshub"] += can_open
                if can_open and email not in readers | link_readers:
                    problems.append({"type": "LEAK", "user": email, "item": record["recordName"]})
                elif email in readers and not can_open and scoped(item):
                    problems.append({"type": "DENIED", "user": email, "item": record["recordName"], "status": status})
        for email in self.probed:
            report[email]["oracle"] = sum(1 for i in items.values()
                                          if not i["trashed"] and scoped(i) and email in strict(i))
            report[email]["link_only"] = sum(1 for i in items.values()
                                             if not i["trashed"] and scoped(i) and email in by_link(i))
        self.last_report = {e.split("@")[0]: dict(c) for e, c in report.items()}
        problems += [{"type": "SIM_UNMODELED", **e} for e in self.sim.call("GET", "/_sim/box/unmodeled") or []]
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[dict[str, Any]], bool] | None = None,
                                    *, allow: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records Box lets them read, and nothing is missing, stale or stored
        twice. ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / Box oracle / link-only): %s", label, self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from Box in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def box_sim() -> BoxSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Box simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = BoxSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def box_sim_people(box_sim: BoxSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for every person of the enterprise but rex (who has none, on purpose), the app user and the
    sync account. Kept after the session, as the other simulator suites do: a deleted email cannot join the org
    again."""
    pipeshub_client._ensure_access_token()
    return {u["login"].lower(): source_user_account(pipeshub_client, u["login"].lower(), u["name"])
            for u in USERS if u["key"] not in NO_ACCOUNT and u.get("user_type") not in NOT_PEOPLE}


@pytest_asyncio.fixture(loop_scope="session")
async def box_world(
    box_sim: BoxSim,
    box_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[BoxWorld, None]:
    world = BoxWorld(box_sim, pipeshub_client, graph_provider, box_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
