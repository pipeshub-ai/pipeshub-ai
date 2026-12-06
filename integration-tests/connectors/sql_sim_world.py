# pyright: ignore-file

"""A SQL connector against its connectors-simulator: what the sync account may see, and who may open it.

Shared by the postgres_sim, mariadb_sim and snowflake_sim suites (``connectors/<name>/sim_world.py``). The SQL
connectors write no per-object permissions: a sync holds what the source account may see, and who may open it is who
may use the connector. On a stack that manages that (``GET /api/v1/connectors/<id>/access`` answers) a new connector
is open to its creator only until it is shared; elsewhere a team connector is open to every member of the org.

After a sync the simulator's oracle says what the account's sync must hold. The differences:

  MISSING       a table, column, view, file or group the oracle has, with no live record
  STALE         a live record (or group) of something that is gone, or that the account may no longer see
  OUT_OF_SCOPE  a live record of something the sync filters leave out
  DUPLICATE     two live records for one object
  LEAK          a person opens a record without being given the connector
  DENIED        a person given the connector cannot open one of its records
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)

A placeholder (the stand-in for a table another one references but the sync did not write) is not compared: it must
not open for anyone (LEAK).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter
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
    from collections.abc import Callable, Iterator

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("sql-sim")

SYNC_TIMEOUT_SEC = int(os.getenv("SQL_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SYNC_QUIET_SEC = int(os.getenv("SQL_SIM_SYNC_QUIET_SEC", "12"))
SETTLE_TIMEOUT_SEC = int(os.getenv("SQL_SIM_SETTLE_TIMEOUT_SEC", "60"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
# Records each person opens per comparison; access is inherited from the database, so a spread sample is enough where
# the test is about what is stored. The access tests open every record of a narrow scope instead.
OPEN_SAMPLE = int(os.getenv("SQL_SIM_OPEN_SAMPLE", "12"))
NOT_INDEXED = "AUTO_INDEX_OFF"
PEOPLE_DOMAIN = "simcorp.example.com"
FAULT_TAG = "sql_sim suite fault"
# label -> what the access tests give that person: the connector itself, a team that is given it, a team that is
# not, or nothing. With the admin who creates the connectors, fifteen.
PEOPLE = (
    *(f"member-{i:02d}" for i in range(1, 9)),
    "granted-1", "granted-2",
    "team-a-1", "team-a-2", "team-a-3",
    "team-b-1",
)
EVERYONE = ["admin", *PEOPLE]


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it, a gateway hiccups (429, 502, 503) or it is too busy
    to answer in time."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
        except (requests.Timeout, requests.ConnectionError):
            if attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


def multiselect(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "multiselect", "value": values}


def number(value: int) -> dict[str, Any]:
    return {"operator": "less_than_or_equal", "type": "number", "value": value}


def boolean(value: bool) -> dict[str, Any]:
    return {"operator": "is", "type": "boolean", "value": value}


class Sim:
    """A simulator's control API (``/_sim/...``)."""

    def __init__(self, base_url: str, timeout: int = 180) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    # The fault file may be shared with other simulators, so only this suite's rules are touched.

    def _others(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        current = self.call("GET", "/_sim/faults")
        rules = current.get("rules") or []
        return current, [r for r in rules if (r.get("effect") or {}).get("message") != FAULT_TAG]

    def set_fault(self, path_regex: str, code: int, **trigger: int) -> None:
        rule = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code, "message": FAULT_TAG},
                **({"trigger": trigger} if trigger else {})}
        _, others = self._others()
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": [*others, rule]})

    def clear_faults(self) -> None:
        current, others = self._others()
        if len(others) != len(current.get("rules") or []):
            self.call("PUT", "/_sim/faults", {"enabled": bool(current.get("enabled")) and bool(others), "rules": others})


class People:
    """The probed PipesHub accounts, and the teams the suite made for them."""

    def __init__(self, users: dict[str, SecondUser], teams: dict[str, str]) -> None:
        self.users = users
        self.teams = teams


@pytest.fixture(scope="session")
def sql_sim_people(pipeshub_client: PipeshubClient) -> Iterator[People]:
    """Fourteen PipesHub accounts besides the admin, and two teams. The accounts are kept after the session: a deleted
    email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    users = {label: source_user_account(pipeshub_client, f"sqlit-{label}@{PEOPLE_DOMAIN}", f"SQL IT {label}")
             for label in PEOPLE}
    teams = {team: create_team(pipeshub_client, [u.user_id for label, u in users.items() if label.startswith(f"{team}-")])
             for team in ("team-a", "team-b")}
    yield People(users, teams)
    for team_id in teams.values():
        delete_team(pipeshub_client, team_id, strict=False)


class SqlSimWorld:
    """One test's connector against the simulator, and the comparison between them.

    A subclass names the connector (``connector_type``, ``auth_type``), gives its credentials (``auth``) and says what
    the oracle holds (``expected``).
    """

    connector_type = ""
    auth_type = "BASIC_AUTH"
    # Record types the connector writes.
    types = ("SQL_TABLE", "SQL_COLUMN")

    def __init__(self, sim: Sim, client: PipeshubClient, graph_provider: GraphProviderProtocol, people: People) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.connector_id: str | None = None
        # Who the connector is given to, on a stack that manages it.
        self.everyone = False
        self.granted_users: set[str] = set()
        self.granted_teams: set[str] = set()
        self.managed = False
        self.last_report: dict[str, dict[str, int]] = {}
        self.last_counts: dict[str, int] = {}

    # ---- the source: for the subclass -----------------------------------------------------------------

    def restore_source(self) -> None:
        """Puts the simulator, and the server behind it, back to the seed's state."""
        raise NotImplementedError

    def auth(self, **overrides: Any) -> dict[str, Any]:
        raise NotImplementedError

    def expected(self, **scope: Any) -> dict[str, Any]:
        """``{record type: set of external ids, "groups": set of external group ids}``. A type the oracle only counts
        gives an int instead (or None when not even that), and its records are checked by their parent table."""
        raise NotImplementedError

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, *, sync_filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None,
                    manual_indexing: bool = True, enable: bool = True, **auth_overrides: Any) -> str | None:
        """Creates a connector (manual indexing by default: most tests are about what is stored and who opens it) and
        runs its first sync. A connector this world made before is removed first."""
        if self.connector_id:
            self.remove_connector()
            self.connector_id = None
            self.everyone, self.granted_users, self.granted_teams = False, set(), set()
        auth = {"authType": self.auth_type, **self.auth(**auth_overrides)}
        name = f"{self.connector_type} (it-sim) {uuid.uuid4().hex[:6]}"
        instance = patiently(lambda: self.client.create_connector(
            connector_type=self.connector_type, instance_name=name, scope="team",
            config={"auth": auth}, auth_type=self.auth_type,
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.managed = self.client.request("GET", f"/api/v1/connectors/{self.connector_id}/access").status_code == 200
        self.set_filters(sync_filters, indexing=indexing, manual_indexing=manual_indexing)
        return await self.enable() if enable else None

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, indexing: dict[str, Any] | None = None,
                    manual_indexing: bool = True) -> None:
        """The connector must be off (``disable``) unless it was never enabled."""
        filters = {"sync": {"values": sync_filters or {}},
                   "indexing": {"values": {"enable_manual_sync": boolean(manual_indexing), **(indexing or {})}}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *,
                             indexing: dict[str, Any] | None = None, manual_indexing: bool = True) -> str | None:
        """Off, new filters, on again, as the UI does; returns the outcome of the sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, indexing=indexing, manual_indexing=manual_indexing)
        return await self.enable()

    def remove_connector(self) -> None:
        if not self.connector_id:
            return
        if os.getenv("SQL_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s for inspection", self.connector_id)
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                patiently(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- who the connector is given to ----------------------------------------------------------------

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

    def _members(self, method: str, users: list[str], teams: list[str]) -> None:
        self._access_call(method, "/members", {"userIds": [self.people.users[u].user_id for u in users],
                                               "teamIds": [self.people.teams[t] for t in teams]})

    def grant(self, users: tuple[str, ...] = (), teams: tuple[str, ...] = ()) -> None:
        self._members("POST", list(users), list(teams))
        self.granted_users |= set(users)
        self.granted_teams |= set(teams)

    def revoke(self, users: tuple[str, ...] = (), teams: tuple[str, ...] = ()) -> None:
        self._members("DELETE", list(users), list(teams))
        self.granted_users -= set(users)
        self.granted_teams -= set(teams)

    def may_open(self, label: str) -> bool:
        if label == "admin" or not self.managed or self.everyone or label in self.granted_users:
            return True
        return any(label.startswith(f"{team}-") for team in self.granted_teams)

    # ---- PipesHub -------------------------------------------------------------------------------------

    def connector(self) -> dict[str, Any]:
        return patiently(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self.connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any], *, retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle()
        before = self.connector().get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not retries:
                raise
            await asyncio.sleep(SYNC_POLL_SEC * 3)
            return await self._run(trigger, retries=retries - 1)
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        finished, quiet_since = before, 0.0
        while True:
            doc = self.connector()
            last = doc.get("lastSyncFinishedAtTimestamp") or 0
            idle = doc.get("status") == AppStatus.IDLE.value
            # The platform may run a sync it declined meanwhile right behind this one, and a full sync relinks every
            # record as it goes: wait until no run has started or ended for a while.
            if last != finished or not idle:
                finished, quiet_since = last, time.monotonic()
            elif finished > before and time.monotonic() - quiet_since >= SYNC_QUIET_SEC:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def _query(self, cypher: str, aql: str) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            return list(await self.graph.execute_query(aql, bind_vars=params) or [])
        return list(await self.graph.client.execute_query(cypher, params) or [])

    async def records(self) -> list[dict[str, Any]]:
        rows = await self._query(
            "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS ext, r.recordType AS type, "
            "r.recordName AS name, r.isDeleted AS isDeleted, r.indexingStatus AS indexing, r.version AS version, "
            "r.externalRevisionId AS revision, r.isPlaceholder AS placeholder",
            "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, ext: r.externalRecordId, "
            "type: r.recordType, name: r.recordName, isDeleted: r.isDeleted, indexing: r.indexingStatus, "
            "version: r.version, revision: r.externalRevisionId, placeholder: r.isPlaceholder}")
        return [r for r in rows if not r.get("isDeleted")]

    async def stored(self) -> list[dict[str, Any]]:
        """The records of the sync, without the placeholders."""
        return [r for r in await self.records() if not r.get("placeholder")]

    async def by_ext(self, record_type: str = "SQL_TABLE") -> dict[str, dict[str, Any]]:
        return {r["ext"]: r for r in await self.stored() if r["type"] == record_type}

    async def groups(self) -> set[str]:
        rows = await self._query(
            "MATCH (g:RecordGroup {connectorId: $c}) RETURN g.externalGroupId AS id",
            "FOR g IN recordGroups FILTER g.connectorId == @c RETURN {id: g.externalGroupId}")
        return {r["id"] for r in rows}

    def stream(self, record_id: str) -> requests.Response:
        """The record's content as the admin streams it; any status comes back."""
        for attempt in range(6):
            self.client._ensure_access_token()
            resp = requests.get(f"{self.client.base_url}{self.client._stream_record_path(record_id)}",
                                headers=self.client._headers(), timeout=180)
            if resp.status_code not in (429, 502, 503):
                break
            time.sleep(min(2 ** attempt, 15))
        return resp

    async def content(self, ext: str, record_type: str = "SQL_TABLE") -> dict[str, Any]:
        resp = self.stream((await self.by_ext(record_type))[ext]["id"])
        assert resp.status_code == 200, f"streaming {ext}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json()

    def _open(self, label: str, record_id: str) -> int:
        """The status of opening a record as a person; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            if label == "admin":
                self.client._ensure_access_token()
                base, headers = self.client.base_url, self.client._headers()
            else:
                user = self.people.users[label]
                base, headers = user.base_url, user.headers
            try:
                status = requests.get(f"{base}/api/v1/knowledgeBase/record/{record_id}", headers=headers,
                                      timeout=60).status_code
            except (requests.Timeout, requests.ConnectionError):
                status = 503
            if status == 401 and label != "admin":
                user.token = log_in(user.base_url, user.email, user.timeout)
            elif status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
            else:
                return status
        return status

    # ---- the comparison --------------------------------------------------------------------------------

    @staticmethod
    def _sample(records: list[dict[str, Any]], size: int) -> list[dict[str, Any]]:
        ordered = sorted(records, key=lambda r: (r["type"], r["ext"]))
        return ordered[:: max(1, len(ordered) // size)][:size] if size else ordered

    async def differences(self, scope: dict[str, Any] | None = None, *, probe: list[str] | None = None,
                          open_all: bool = False) -> list[dict[str, Any]]:
        """Every way PipesHub differs from the oracle's answer for ``scope`` (the subclass's ``expected`` keywords) and
        from who the connector is given to, for ``probe`` (default: the admin and two members)."""
        labels = probe or ["admin", "member-01", "member-02"]
        want = self.expected(**(scope or {}))
        # What the account may see with no filter: a record outside the scope but in here is filtered out, not gone.
        unfiltered = self.expected() if scope else want
        everything = await self.records()
        records = [r for r in everything if not r.get("placeholder")]
        placeholders = [r for r in everything if r.get("placeholder")]
        groups = await self.groups()
        problems: list[dict[str, Any]] = [
            {"type": "LEAK", "user": label, "id": f"placeholder {r['ext']}"}
            for r in self._sample(placeholders, OPEN_SAMPLE) for label in labels
            if await asyncio.to_thread(self._open, label, r["id"]) == 200
        ]

        def known(record_type: str, ext: str) -> bool:
            have = unfiltered.get(record_type)
            return isinstance(have, set) and ext in have

        seen = Counter((r["type"], r["ext"]) for r in records)
        problems += [{"type": "DUPLICATE", "id": ext, "records": n} for (_, ext), n in seen.items() if n > 1]
        for record_type in self.types:
            expected = want.get(record_type, set())
            have = {ext for t, ext in seen if t == record_type}
            if isinstance(expected, set):
                problems += [{"type": "MISSING", "id": e, "kind": record_type} for e in sorted(expected - have)]
                problems += [{"type": "OUT_OF_SCOPE" if known(record_type, e) else "STALE", "id": e,
                              "kind": record_type} for e in sorted(have - expected)]
                continue
            parents = want["SQL_TABLE"]
            problems += [{"type": "STALE", "id": e, "kind": record_type}
                         for e in sorted(have) if not any(e.startswith(f"{p}.") for p in parents)]
            if expected is not None and expected != len(have):
                problems.append({"type": "MISSING" if len(have) < expected else "STALE", "kind": record_type,
                                 "id": f"{len(have)} records, oracle counts {expected}"})
        problems += [{"type": "STALE", "id": f"{r['type']} {r['ext']}"} for r in records if r["type"] not in self.types]
        problems += [{"type": "MISSING", "id": g, "kind": "group"} for g in sorted(want["groups"] - groups)]
        problems += [{"type": "STALE", "id": g, "kind": "group"} for g in sorted(groups - want["groups"])]

        sample = records if open_all else self._sample(records, OPEN_SAMPLE)
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(label: str, record: dict[str, Any]) -> tuple[str, dict[str, Any], int]:
            async with gate:
                return label, record, await asyncio.to_thread(self._open, label, record["id"])

        report = {label: {"opens": 0, "expected": len(sample) if self.may_open(label) else 0} for label in labels}
        for label, record, status in await asyncio.gather(*(one(l, r) for r in sample for l in labels)):
            if status != 200 and status not in NO_ACCESS_STATUSES:
                problems.append({"type": "UNSETTLED", "user": label, "id": record["ext"], "status": status})
                continue
            report[label]["opens"] += status == 200
            if status == 200 and not self.may_open(label):
                problems.append({"type": "LEAK", "user": label, "id": record["ext"]})
            elif status != 200 and self.may_open(label):
                problems.append({"type": "DENIED", "user": label, "id": record["ext"], "status": status})
        self.last_report = report
        self.last_counts = {**Counter(r["type"] for r in records), "groups": len(groups)}
        return [p for p in problems if not self.tolerated(p)]

    def tolerated(self, problem: dict[str, Any]) -> bool:
        """A difference that is a known bug with a strict xfail test of its own, so it does not fail every other test."""
        return False

    async def reindex_one(self, ext: str) -> None:
        """Asks for one record to be indexed and waits until it has left manual indexing."""
        record = (await self.by_ext())[ext]
        patiently(lambda: self.client.reindex_record(record["id"]))
        await self.wait_indexing(lambda rows: rows[ext]["indexing"] != NOT_INDEXED, f"{ext} to be queued")

    async def wait_indexing(self, done: Callable[[dict[str, dict[str, Any]]], bool], what: str,
                            record_type: str = "SQL_TABLE") -> None:
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC * 3
        while not done(await self.by_ext(record_type)):
            assert time.monotonic() < deadline, f"gave up waiting for {what}"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def assert_matches_source(self, label: str, scope: dict[str, Any] | None = None, *,
                                    probe: list[str] | None = None, open_all: bool = False) -> None:
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences(scope, probe=probe, open_all=open_all)
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: stored %s; opens/expected %s", label, self.last_counts,
                    {k: f"{v['opens']}/{v['expected']}" for k, v in self.last_report.items()})
        assert not problems, (
            f"{label}: PipesHub differs from the source in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )


async def run_sharing_story(world: SqlSimWorld, scope: dict[str, Any]) -> None:
    """Fifteen people through not shared, given to two people and a team, everyone, and taken back. ``scope`` is the
    connector's sync filter as ``expected`` takes it, kept narrow: every person opens every record."""

    async def check(label: str) -> None:
        await world.assert_matches_source(label, scope, probe=EVERYONE, open_all=True)

    if not world.managed:
        await check("team connector, every member")
        return
    await check("not shared: its creator only")
    world.grant(users=("granted-1", "granted-2"), teams=("team-a",))
    await check("given to two people and team-a")
    world.share_with_everyone(True)
    await check("shared with everyone")
    world.share_with_everyone(False)
    world.revoke(users=("granted-2",), teams=("team-a",))
    await check("everyone off, granted-2 and team-a taken back")
    assert succeeded(await world.sync(full=True))
    await check("after a full sync")


def sim_at(env: str) -> Sim:
    """The simulator whose control API ``env`` names; the suite skips (or fails, where it must run) without it."""
    url = os.getenv(env, "").strip()
    if not url:
        source_unavailable("The database simulator this suite syncs from is not configured.", secrets=[env])
    sim = Sim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{env}={url} is set but the simulator does not answer: {exc}")
    return sim


def make_world_fixture(cls: type[SqlSimWorld], sim_fixture: str) -> Any:
    """The per-test world fixture of one connector."""

    @pytest_asyncio.fixture(loop_scope="session")
    async def world(request: pytest.FixtureRequest, sql_sim_people: People, pipeshub_client: PipeshubClient,
                    graph_provider: GraphProviderProtocol):
        w = cls(request.getfixturevalue(sim_fixture), pipeshub_client, graph_provider, sql_sim_people)
        w.restore_source()
        try:
            yield w
        finally:
            w.remove_connector()

    return world
