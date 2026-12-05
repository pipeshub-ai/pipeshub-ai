# pyright: ignore-file

"""GitHub Teams against the connectors-simulator: an organisation the test owns, and who may read what.

The simulator answers GitHub's REST and GraphQL APIs (`connsim serve github`, docs/GITHUB-SIMULATOR.md). The
connector calls GitHub's fixed hosts over HTTPS (api.github.com, github.com), so in the stack a TLS front takes
those names and passes each request to the simulator (deployment/docker-compose/integration/
docker-compose.integration.github-sim.yml). This process drives the simulator through its control API on the
published port (``GITHUB_TEAMS_SIM_URL``).

Each test loads an organisation, creates a connector for it, syncs, changes the organisation and syncs again. After
a sync the simulator's oracle (``/_sim/github/expected``, GitHub's documented permission rules) says who may read
each repository. Every probed person is a PipesHub account, logged in, and opens every record of the connector
(``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on). What they should open:

  - a public repository's records: everyone in the PipesHub organisation (the connector grants them to the whole
    organisation: anyone with a GitHub account may read them, and PipesHub cannot tell who has one);
  - any other record: whoever has an account among the repository's readers, where the account is the one the
    connector can tie to the person's address: an organisation member's verified-domain e-mail (the sync account
    owns the organisation), else the public profile e-mail. An account that shows neither (an outside collaborator
    with a private e-mail) is tied to no one: GitHub gives the connector no way to find its address;
  - the connector's creator: also what the sync account reads (PipesHub links them to it).

The differences:

  LEAK       a person opens a record GitHub does not let their account read
  DENIED     a person's account may read a record but PipesHub refuses it
  MISSING    an issue, pull request or file in the sync's scope has no live record
  STALE      a record of something gone from GitHub, or outside the sync's scope, is still live
  DUPLICATE  two live records for one item
  UNSETTLED  opening a record answered neither 200 nor a refusal (a 5xx, an expired login)
  SIM_UNMODELED / SIM_SPEC  the connector sent a request the simulator does not model, or a response broke
             GitHub's OpenAPI description: the comparison would prove nothing
"""

from __future__ import annotations

import asyncio
import fnmatch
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
from helper.record_access import record_access_status
from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    _seed_password,
    _wait_for_graph_user,
    log_in,
)
from helper.source_credentials import source_unavailable
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

from connectors.github_teams.sim_instances import (
    EMAIL_DOMAIN,
    ORG,
    PEOPLE,
    REPO_KEYS,
    TOKEN,
    base_instance,
    email,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("github-teams-sim")

CONNECTOR_TYPE = "GitHub Teams"
SIM_URL_ENV = "GITHUB_TEAMS_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("GITHUB_TEAMS_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 5
SETTLE_TIMEOUT_SEC = int(os.getenv("GITHUB_TEAMS_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
ADMIN = "admin"
HTTP_TOO_MANY_REQUESTS = 429


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: float) -> dict[str, Any]:
    """A simulator fault rule: requests whose path matches answer ``code`` in GitHub's error shape."""
    rule: dict[str, Any] = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def list_value(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": values}


class _Patient:
    """The PipesHub client, retrying a call the API refused with 429: the suite polls several connectors at once,
    and a shared stack's rate limit counts other callers too."""

    def __init__(self, client: PipeshubClient, attempts: int = 8) -> None:
        self._client = client
        self._attempts = attempts

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._client, name)
        if not callable(target):
            return target

        def patient(*args: Any, **kwargs: Any) -> Any:
            for attempt in range(self._attempts):
                try:
                    return target(*args, **kwargs)
                except PipeshubClientError as exc:
                    if "HTTP 429" not in str(exc) or attempt == self._attempts - 1:
                        raise
                    time.sleep(5 * (attempt + 1))
            return None

        return patient


class GitHubSim:
    """The simulator's control API (``/_sim/...``), which is never faulted."""

    def __init__(self, base_url: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def load(self, instance: dict[str, Any], behaviours: dict[str, Any] | None = None) -> None:
        self.call("DELETE", "/_sim/faults")
        self.call("DELETE", "/_sim/github/behaviours")
        if behaviours:
            self.call("PUT", "/_sim/github/behaviours", behaviours)
        self.call("PUT", "/_sim/github/scenario", instance)
        self.call("POST", "/_sim/github/stats/reset")

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/github/expected")


class GitHubWorld:
    """One test's organisation, its connectors (PipesHub syncs one repository per connector instance), and the
    comparison between them."""

    def __init__(self, sim: GitHubSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser], admin_email: str) -> None:
        self.sim = sim
        self.client = _Patient(client)
        self.graph = graph_provider
        self.people = people
        self.admin_email = admin_email.lower()
        self.connectors: dict[str, str] = {}  # connector id -> the repository key it is set to sync
        self.branch: str | None = None
        self.exclude: list[str] = []
        self.since: int | None = None  # epoch seconds of the "updated since" window
        self.indexing: dict[str, bool] = {}
        self._fault_rules: list[dict[str, Any]] = []
        self.tally: dict[str, list[int]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, instance: dict[str, Any] | None = None, *, repos: list[str] | None = None,
                    behaviours: dict[str, Any] | None = None, indexing: dict[str, bool] | None = None,
                    enable: bool = True) -> str | None:
        """Load the organisation and create one connector per repository (all of them unless ``repos``);
        enabled, return the first sync's outcome ("succeeded" only when every connector's did)."""
        self.sim.load(instance or base_instance(), behaviours)
        self.indexing = dict(indexing or {})
        for key in repos or REPO_KEYS:
            created = self.client.create_connector(
                connector_type=CONNECTOR_TYPE, instance_name=f"github-teams-sim-{key}-{uuid.uuid4().hex[:6]}",
                scope="team", config={"auth": {"token": TOKEN}}, auth_type="API_TOKEN",
            )
            assert created.connector_id, "Connector must have a valid ID"
            self.connectors[created.connector_id] = key
            self.client.update_connector_filters_sync_config(created.connector_id, filters=self._filters(key))
        if not enable:
            return None
        return await self.enable()

    def _filters(self, key: str) -> dict[str, Any]:
        values: dict[str, Any] = {"repo_ids": list_value([self.full_name(key)])}
        if self.branch:
            values["branch"] = {"operator": "in", "type": "select", "value": [self.branch]}
        if self.exclude:
            values["exclude_paths"] = list_value(self.exclude)
        if self.since is not None:
            values["modified"] = {"operator": "is_after", "type": "datetime",
                                  "value": {"start": self.since * 1000, "end": None}}
        return {"sync": {"values": values},
                "indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": v}
                                        for k, v in self.indexing.items()}}}

    @staticmethod
    def _overall(outcomes: list[str | None]) -> str | None:
        return next((o for o in outcomes if not succeeded(o)), outcomes[0] if outcomes else None)

    async def enable(self) -> str | None:
        outcome = self._overall(await asyncio.gather(*(
            self._run(cid, lambda cid=cid: self.client.toggle_sync(cid, enable=True)) for cid in self.connectors)))
        stats = self.sim.call("GET", "/_sim/github/stats")
        assert stats["total_calls"] > 0, (
            f"the connectors never called the simulator (sync outcome {outcome}, stats {stats})")
        return outcome

    async def reconfigure(self, *, select: str | None = None, branch: str | None = "",
                          exclude: list[str] | None = None, since: int | None | str = "",
                          indexing: dict[str, bool] | None = None) -> str | None:
        """Change the connectors' filters the way the admin does (disable, save, enable) and wait for the sync
        that follows. ``select`` picks another repository for a world of one connector. Arguments left out keep
        their value."""
        if select is not None:
            assert len(self.connectors) == 1, "select is for a world of one connector"
            self.connectors = dict.fromkeys(self.connectors, select)
        if branch != "":
            self.branch = branch
        if exclude is not None:
            self.exclude = list(exclude)
        if since != "":
            self.since = since  # type: ignore[assignment]
        if indexing is not None:
            self.indexing = dict(indexing)
        for cid, key in self.connectors.items():
            await self._wait_idle(cid)
            self.client.toggle_sync(cid, enable=False)
            self.client.update_connector_filters_sync_config(cid, filters=self._filters(key))
        return await self.enable()

    def remove_connector(self) -> None:
        if os.getenv("GITHUB_TEAMS_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connectors %s for inspection", sorted(self.connectors))
            return
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        for cid in self.connectors:
            try:
                self.client.toggle_sync(cid, enable=False)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Could not disable connector %s", cid)
            try:
                self.client.delete_connector(cid)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", cid)

    @staticmethod
    def full_name(key: str) -> str:
        return f"{ORG}/{key}"

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        return self.sim.call("POST", "/_sim/github/ops", list(ops))["results"]

    def faults(self, *rules: dict[str, Any]) -> None:
        self.sim.call("DELETE", "/_sim/faults")
        self.sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})
        self._fault_rules = list(rules)

    def clear_faults(self) -> None:
        """Remove the faults, failing when none of them fired: a test whose fault the connector never reached
        proves nothing."""
        fired = {entry["rule"] for entry in self.sim.call("GET", "/_sim/faults/log")}
        rules, self._fault_rules = self._fault_rules, []
        self.sim.call("DELETE", "/_sim/faults")
        assert not rules or fired, f"no injected fault fired, so the test proves nothing: {rules}"

    # ---- PipesHub -------------------------------------------------------------------------------------

    async def _wait_idle(self, cid: str) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self.client.get_connector(cid).get("status") in running:
            assert time.monotonic() < deadline, f"connector {cid} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, cid: str, trigger: Callable[[], Any]) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle(cid)
        before = self.client.get_connector(cid).get("lastSyncFinishedAtTimestamp") or 0
        await asyncio.to_thread(trigger)
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self.client.get_connector(cid)
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s (%s) ended: %s", cid, self.connectors[cid], doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {cid} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, *, full: bool = False) -> str | None:
        return self._overall(await asyncio.gather(*(
            self._run(cid, lambda cid=cid: self.client.resync_connector(cid, full_sync=full))
            for cid in self.connectors)))

    async def records(self) -> list[dict[str, Any]]:
        """Every live record of the world's connectors, with the connector it belongs to."""
        params = {"cs": sorted(self.connectors)}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId IN @cs RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, recordName: r.recordName, recordType: r.recordType, connectorId: r.connectorId, "
                "indexingStatus: r.indexingStatus, isDeleted: r.isDeleted}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record) WHERE r.connectorId IN $cs RETURN r.id AS id, r.externalRecordId AS "
                "externalRecordId, r.recordName AS recordName, r.recordType AS recordType, r.connectorId AS "
                "connectorId, r.indexingStatus AS indexingStatus, r.isDeleted AS isDeleted", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def by_external_id(self) -> dict[str, dict[str, Any]]:
        return {r["externalRecordId"]: r for r in await self.records()}

    # ---- GitHub's answer ------------------------------------------------------------------------------

    def _bound(self, exp: dict[str, Any]) -> dict[str, set[str]]:
        """PipesHub address -> the accounts the connector can tie to it (see the module docstring)."""
        orgs = [o for o in exp["orgs"] if o["login"] == ORG]
        verified = {login for o in orgs if o["verified_domain"] and o["members"].get(exp["sync_account"]) == "admin"
                    for login in o["members"]}
        principals = {login for o in orgs for login in [*o["members"], *o["outside_collaborators"]]}
        out: dict[str, set[str]] = defaultdict(set)
        for u in exp["users"]:
            if u["login"] not in principals:
                continue
            address = u["corporate_email"] if u["login"] in verified and u["corporate_email"] else u["email"]
            if address:
                out[address.lower()].add(u["login"])
        return out

    def _excluded(self, path: str) -> bool:
        return any(fnmatch.fnmatch(path, glob.rstrip("/") + "/*") if glob.endswith("/") else fnmatch.fnmatch(path, glob)
                   for glob in self.exclude)

    def _truth(self, exp: dict[str, Any], key: str) -> Callable[[str], tuple[set[str], bool] | None]:
        """For a connector set to sync repository ``key``: external record id -> (readers, public), or None when
        it is gone or outside that connector's scope."""
        repos = {r["id"]: r for r in exp["repos"] if r["key"] == key}
        items = {(i["repo_id"], i["kind"], i["number"]): i for i in exp["issues"]}
        files: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
        for f in exp["files"]:
            on_branch = f["branch"] == self.branch if self.branch else f["default_branch"]
            if f["repo_id"] in repos and on_branch and not self._excluded(f["path"]):
                files[f["repo_id"]][f["path"]] = f

        def truth(external_id: str) -> tuple[set[str], bool] | None:
            if external_id.startswith("https://"):
                return None  # this suite's scenarios have no uploads
            head, _, rest = external_id.lstrip("/").partition("/")
            repo = repos.get(int(head)) if head.isdigit() else None
            if repo is None or repo["deleted"]:
                return None
            kind, _, tail = rest.partition("/")
            if kind in ("issues", "pull"):
                item = items.get((repo["id"], "pull" if kind == "pull" else "issue", int(tail or 0)))
                if item is None or not item["live"] or not self._in_window(item):
                    return None
                return set(item["readers"]), item["public"]
            if kind == "blob":
                hit = files[repo["id"]].get(tail)
                return (set(hit["readers"]), hit["public"]) if hit else None
            if kind == "tree":
                inside = any(p.startswith(tail + "/") for p in files[repo["id"]])
                return (set(repo["readers"]), repo["public"]) if inside else None
            return None

        return truth

    def _in_window(self, item: dict[str, Any]) -> bool:
        return self.since is None or item["updated_at"] >= self.since

    def expected_ids(self, exp: dict[str, Any]) -> dict[str, str]:
        """external record id -> what it is, for every issue, pull request and file the sync must hold."""
        out: dict[str, str] = {}
        for key in set(self.connectors.values()):
            truth = self._truth(exp, key)
            for i in exp["issues"]:
                ext = f"{i['repo_id']}/{'pull' if i['kind'] == 'pull' else 'issues'}/{i['number']}"
                if truth(ext) is not None:
                    out[ext] = f"{i['kind']} {i['repo']}#{i['number']}"
            for f in exp["files"]:
                ext = f"/{f['repo_id']}/blob/{f['path']}"
                if truth(ext) is not None:
                    out[ext] = f"file {f['repo']}:{f['path']}"
        return out

    # ---- the comparison --------------------------------------------------------------------------------

    async def _who_opens(self, records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(person: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                for attempt in range(6):
                    status = await asyncio.to_thread(record_access_status, user, record_id)
                    if status != HTTP_TOO_MANY_REQUESTS:
                        break
                    await asyncio.sleep(5 * (attempt + 1))
                return (person, record_id), status

        pairs = [(person, user, r["id"]) for r in records for person, user in self.people.items()]
        return dict(await asyncio.gather(*(one(*pair) for pair in pairs)))

    async def differences(self, *, check_missing: bool = True) -> list[dict[str, Any]]:
        exp = self.sim.expected()
        truths = {cid: self._truth(exp, key) for cid, key in self.connectors.items()}
        bound = self._bound(exp)
        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        if check_missing:
            problems += [{"type": "MISSING", "item": what, "id": ext}
                         for ext, what in self.expected_ids(exp).items() if ext not in by_external]
        problems += [{"type": "DUPLICATE", "item": recs[0]["recordName"], "id": ext}
                     for ext, recs in by_external.items() if len(recs) > 1]
        opened = await self._who_opens(records)
        tally: dict[str, list[int]] = {person: [0, 0] for person in self.people}  # [opened, may open]
        for record in records:
            fact = truths[record["connectorId"]](record["externalRecordId"])
            for person in self.people:
                status = opened[(person, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": person, "item": record["recordName"],
                                     "status": status})
                    continue
                can_open = status == 200
                tally[person][0] += can_open
                if fact is None:
                    if can_open:
                        problems.append({"type": "STALE", "user": person, "item": record["recordName"],
                                         "id": record["externalRecordId"]})
                    continue
                readers, public = fact
                accounts = {exp["sync_account"]} if person == ADMIN else bound.get(email(person).lower(), set())
                may = public or bool(accounts & readers)
                tally[person][1] += may
                if can_open and not may:
                    problems.append({"type": "LEAK", "user": person, "item": record["recordName"]})
                elif may and not can_open:
                    problems.append({"type": "DENIED", "user": person, "item": record["recordName"],
                                     "status": status})
        self.tally = tally
        logger.info("records %s; per person [opens, may open]: %s", len(records), tally)
        problems += [{"type": "SIM_UNMODELED", **e} for e in self.sim.call("GET", "/_sim/github/unmodeled")]
        problems += [{"type": "SIM_SPEC", **e} for e in self.sim.call("GET", "/_sim/github/spec-problems")]
        return problems

    async def assert_matches_source(self, label: str, **kwargs: Any) -> None:
        """Every probed person opens exactly the records GitHub lets their account read, and nothing is missing,
        stale or stored twice."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences(**kwargs)
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        assert not problems, (
            f"{label}: PipesHub differs from GitHub in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}"
        )


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def github_teams_sim() -> GitHubSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The GitHub simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = GitHubSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


def _account(client: PipeshubClient, address: str, name: str) -> SecondUser:
    """A logged-in PipesHub account with the address the connector ties a GitHub account to."""
    resp = requests.post(f"{client.base_url}/api/v1/users", headers=client._headers(),
                         json={"fullName": name, "email": address}, timeout=client.timeout_seconds)
    created = resp.json() if resp.status_code < 400 else {}
    graph_user = _wait_for_graph_user(client, address)
    user_id = str(created.get("_id") or created.get("id") or graph_user.get("userId") or "")
    graph_id = str(graph_user.get("id") or "")
    if not user_id or not graph_id:
        raise RuntimeError(f"no usable PipesHub account for {address}: created={created} graph={graph_user}")
    _seed_password(client.org_id, user_id, address)
    token = log_in(client.base_url, address, client.timeout_seconds)
    return SecondUser(user_id=user_id, graph_id=graph_id, email=address, token=token,
                      base_url=client.base_url, timeout=client.timeout_seconds)


def admin_person(client: PipeshubClient) -> SecondUser:
    """The suite's own login, which creates every connector, as a probed person."""
    client._ensure_access_token()
    token = client._access_token
    return SecondUser(user_id=str(client.acting_user_id or ""), graph_id="", email=ADMIN, token=token,
                      base_url=client.base_url, timeout=client.timeout_seconds)


@pytest.fixture(scope="session")
def github_teams_sim_people(pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A PipesHub account for every probed person (``sim_instances.PEOPLE``), under ``EMAIL_DOMAIN``. Kept after
    the session, as the other simulator suites do: a deleted address cannot join the organisation again."""
    pipeshub_client._ensure_access_token()
    assert EMAIL_DOMAIN.endswith(".example.com")
    people = {name: _account(pipeshub_client, email(name), f"GitHub sim {name}") for name in PEOPLE}
    people[ADMIN] = admin_person(pipeshub_client)
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def github_teams_world(
    github_teams_sim: GitHubSim,
    github_teams_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[GitHubWorld, None]:
    world = GitHubWorld(github_teams_sim, pipeshub_client, graph_provider, github_teams_sim_people, ADMIN)
    try:
        yield world
    finally:
        world.remove_connector()
