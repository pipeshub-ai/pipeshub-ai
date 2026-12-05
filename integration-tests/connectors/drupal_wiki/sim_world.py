# pyright: ignore-file

"""Drupal Wiki against the connectors-simulator: a wiki the test owns, and who may read what in it.

The simulator answers Drupal Wiki's REST API v1 and the two queries of its internal GraphQL API the connector reads
(space members and the page tree). The PipesHub container reaches it by its compose service name
(``DRUPAL_WIKI_SIM_CONNECTOR_URL``, ``http://drupalwiki-sim``): a private address, which PipesHub allows for a
self-hosted source unless PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on. This process drives the simulator through its
control API on the published port (``DRUPAL_WIKI_SIM_URL``).

The wiki is the simulator's generated one (a fixed seed): ten ordinary spaces, open and protected, plus a space for
each edge case (a deep and a wide page tree, a space of exactly one listing page with a page of exactly one listing
page of attachments, odd titles, empty spaces, a protected space without members, one read only through groups, one
whose members hold no Reader role, a public space, system spaces, a personal workspace, the trash), about sixty
people (some blocked, two without an e-mail, one whose blocked old account shares its e-mail with its new one) and
sixty groups. Each test resets it, changes it through the simulator's mutations, creates a connector, syncs, changes
it again and syncs again.

After a sync the simulator's oracle (``/_sim/drupalwiki/expected``: a space's rights apply to its pages and their
attachments; an open space is read by every enabled user; a protected space only by holders of the Reader role,
directly or through a group; a page shared into a space is read by that space's readers; a blocked user reads
nothing) says who may read each page. Each probed person is a PipesHub account with that e-mail, logged in, who opens
every record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on).
The differences:

  LEAK       a person opens a record Drupal Wiki does not let them read
  DENIED     a person can read a page in Drupal Wiki but PipesHub refuses its record
  MISSING    a page or attachment the sync covers has no live record
  STALE      a record of something gone, or outside the sync's filters, still opens for someone
  DUPLICATE  two live records for one page or attachment
  SPACE      a space the sync covers has no record group
  UNSETTLED  opening a record answered neither 200 nor a refusal (after retries)
  SIM_GAP    the connector sent a request the simulator does not model: the comparison would prove nothing

Known differences have types of their own (``KNOWN``), so a test can allow them by name and a strict xfail test can
require them gone. Only reserved example domains get accounts.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from config import MONGO_DB_NAME, MONGO_URI
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]
from pymongo import MongoClient

from helper.second_user import (
    NO_ACCESS_STATUSES,
    SecondUser,
    _wait_for_graph_user,
    log_in,
    source_user_account,
)
from helper.source_credentials import source_unavailable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

logger = logging.getLogger("drupal-wiki-sim")

CONNECTOR_TYPE = "Drupal Wiki"
SIM_URL_ENV = "DRUPAL_WIKI_SIM_URL"
CONNECTOR_URL = os.getenv("DRUPAL_WIKI_SIM_CONNECTOR_URL", "http://drupalwiki-sim")
# The simulator's default token (knob `token`), not a credential.
TOKEN = "pat:dash"
SYNC_TIMEOUT_SEC = int(os.getenv("DRUPAL_WIKI_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("DRUPAL_WIKI_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = int(os.getenv("DRUPAL_WIKI_SIM_OPEN_CONCURRENCY", "8"))
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example")
OUTSIDER = "outsider@drupalwiki-it.example.com"
OPEN = ("ANONYMOUS", "AUTHENTICATED")
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
CONNECTOR = "backend/python/app/connectors/sources/drupal_wiki/connector.py"

# Differences PipesHub is known to have, by cause (file:line in pipeshub-ai). Allowed by default; each has a strict
# xfail test that requires it gone.
KNOWN: dict[str, str] = {
    "LEAK_MEMBER_NOT_READER": f"{CONNECTOR}:1161: a protected space is granted to every member its member query "
                              "names, whatever their role, though only the Reader role reads it "
                              "(help.drupal-wiki.com/node/363)",
    "LEAK_SAME_EMAIL": f"{CONNECTOR}:1168: a protected space is granted by e-mail, and {CONNECTOR}:826 drops a blocked "
                       "account's e-mail from the blocked list when an enabled account has it too, so the roles of a "
                       "blocked old account are granted to the new account with the same e-mail",
    "LEAK_BLOCKED": f"{CONNECTOR}:786: a blocked or deleted wiki user is skipped, not marked inactive, so the account "
                    "keeps its link to the connector and, through the org-wide grant of an open space "
                    f"({CONNECTOR}:1152), goes on reading every open space",
    "DENIED_SHARE": f"{CONNECTOR}:1323: a page shared into another space is left to its home space, so the readers "
                    "the share gives (help.drupal-wiki.com/node/461) are refused",
}


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def is_example(address: str) -> bool:
    domain = address.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_DOMAINS)


def space_filter(space_ids: Iterable[int], operator: str = "in") -> dict[str, Any]:
    return {"space_ids": {"operator": operator, "type": "list", "value": sorted(str(s) for s in space_ids)}}


def extension_filter(extensions: Iterable[str], operator: str = "in") -> dict[str, Any]:
    return {"file_extensions": {"operator": operator, "type": "list", "value": sorted(extensions)}}


def switch_off(*names: str) -> dict[str, Any]:
    return {name: {"operator": "is", "type": "boolean", "value": False} for name in names}


def extension(file_name: str | None) -> str | None:
    """The connector's reading of an attachment's extension (connector.py `_attachment_extension`)."""
    return file_name.rsplit(".", 1)[-1].lower() if file_name and "." in file_name else None


def op(kind: str, /, **args: Any) -> dict[str, Any]:
    """One simulator mutation (connsim drupalwiki events.py)."""
    return {"op": kind, "args": args}


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule: requests whose path matches answer ``code`` in Drupal Wiki's error shape."""
    rule: dict[str, Any] = {"match": {"path_regex": path_regex}, "effect": {"type": "status", "code": code}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, again while the stack answers 429, 502 or 503 (a busy shared stack does)."""
    for attempt in range(attempts):
        try:
            result = call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 20))
            continue
        if isinstance(result, requests.Response) and result.status_code in (429, 502, 503) \
                and attempt < attempts - 1:
            time.sleep(min(3 * (attempt + 1), 20))
            continue
        return result
    return None


class DrupalWikiSim:
    """The simulator's control API (``/_sim/...``, never faulted) and, for the member lists, its GraphQL API."""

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

    def reset(self, knobs: dict[str, Any] | None = None) -> None:
        """The generated wiki as built, its switches at their defaults (plus ``knobs``), no faults or gaps."""
        self.call("POST", "/_sim/reset")
        self.call("DELETE", "/_sim/faults")
        self.call("DELETE", "/_sim/drupalwiki/gaps")
        self.call("DELETE", "/_sim/drupalwiki/triggers")
        if knobs:
            self.knobs(knobs)
        self.call("POST", "/_sim/calls/reset")

    def knobs(self, values: dict[str, Any]) -> None:
        self.call("PUT", "/_sim/drupalwiki/knobs", values)

    def mutate(self, *steps: dict[str, Any]) -> list[dict[str, Any]]:
        return self.call("POST", "/_sim/drupalwiki/mutate", list(steps))

    def expected(self, include: Iterable[int] = (), exclude: Iterable[int] = ()) -> dict[str, Any]:
        params = {"readers": "page"}
        if include:
            params["include"] = ",".join(str(i) for i in include)
        if exclude:
            params["exclude"] = ",".join(str(i) for i in exclude)
        return self.call("GET", "/_sim/drupalwiki/expected", **params)

    def members(self, space_id: int, required: bool = True) -> tuple[list[dict[str, Any]], list[int]] | None:
        """Everyone holding a role on a space, as the wiki's member query names them: (users, group ids). None, unless
        ``required``, when the wiki refuses the query (a test switched GraphQL or the token off)."""
        resp = self.http.post(
            f"{self.base_url}/graphql", timeout=self.timeout,
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"operationName": "RoleMemberManagerData", "variables": {"spaceId": space_id},
                  "query": "query RoleMemberManagerData($spaceId: Int!) { spaceRoleUserMembers(spaceId: $spaceId) "
                           "{ id email } spaceRoleGroupMembers(spaceId: $spaceId) { id } }"})
        data = (resp.json().get("data") or {}) if resp.headers.get("content-type", "").startswith("application/json") else {}
        if not required and (resp.status_code != 200 or not data):
            return None
        assert resp.status_code == 200 and data, f"member query for space {space_id}: {resp.status_code} {resp.text[:300]}"
        users = [{"id": int(u["id"]), "email": u.get("email")} for u in data["spaceRoleUserMembers"] or []]
        return users, [int(g["id"]) for g in data["spaceRoleGroupMembers"] or []]

    def calls(self) -> int:
        return int((self.call("GET", "/_sim/calls") or {}).get("total") or 0)

    def gaps(self) -> list[dict[str, Any]]:
        return self.call("GET", "/_sim/drupalwiki/gaps") or []


@dataclass
class Prober:
    """Someone who opens records."""

    email: str
    user: SecondUser
    why: str


class DrupalWikiWorld:
    """One test's wiki, its connector, and the comparison between them."""

    def __init__(self, sim: DrupalWikiSim, client: PipeshubClient, graph: Any, people: dict[str, Prober]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.people = people
        self.connector_id: str | None = None
        self.include: set[int] = set()
        self.exclude: set[int] = set()
        self.attachment_in: Callable[[dict[str, Any]], bool] = lambda attachment: True
        self.x: dict[str, Any] = {}
        self.last_report: dict[str, dict[str, int]] = {}
        self._fault_rules: list[dict[str, Any]] = []
        # The member lists last read; kept for a wiki that has since started refusing the member query.
        self.granted: dict[int, tuple[set[int], set[str]]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, *setup: dict[str, Any], knobs: dict[str, Any] | None = None,
                    include: Iterable[int] = (), exclude: Iterable[int] = (),
                    sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None, enable: bool = True) -> str | None:
        """Resets the wiki and applies ``setup``, creates a connector for it (manual indexing by default: these
        tests are about who sees what), with its space filter from ``include`` / ``exclude``, and runs its first
        sync."""
        self.sim.reset(knobs)
        if setup:
            self.sim.mutate(*setup)
        self.include, self.exclude = set(include), set(exclude)
        self.oracle()
        config = {"auth": {"baseUrl": CONNECTOR_URL, "apiToken": TOKEN}}
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Drupal Wiki (it-drupal-wiki) {uuid.uuid4().hex[:8]}",
            scope="team", config=config, auth_type="API_TOKEN"))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.set_filters(sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        if not enable:
            return None
        return await self.enable()

    def _space_filter(self) -> dict[str, Any]:
        if self.include:
            return space_filter(self.include)
        if self.exclude:
            return space_filter(self.exclude, "not_in")
        return {}

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None) -> None:
        """Sync and indexing filters; the space filter comes from ``include`` / ``exclude``. The connector must be off
        (``disable``) unless it was never enabled."""
        values = {**(MANUAL_INDEXING if manual_indexing else AUTO_INDEXING), **(indexing or {})}
        filters = {"sync": {"values": {**self._space_filter(), **(sync_filters or {})}},
                   "indexing": {"values": values}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self) -> str | None:
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        assert self.sim.calls() > 0, f"the connector never called the simulator at {CONNECTOR_URL} (outcome {outcome})"
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, *, include: Iterable[int] = (), exclude: Iterable[int] = (),
                             sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                             indexing: dict[str, Any] | None = None) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; the outcome of the
        sync that follows."""
        await self.disable()
        self.include, self.exclude = set(include), set(exclude)
        self.set_filters(sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        try:
            self.sim.call("DELETE", "/_sim/faults")
            self.sim.call("DELETE", "/_sim/drupalwiki/triggers")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("DRUPAL_WIKI_SIM_KEEP_CONNECTOR") == "1" or not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                patiently(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- the source -----------------------------------------------------------------------------------

    def mutate(self, *steps: dict[str, Any]) -> list[dict[str, Any]]:
        return self.sim.mutate(*steps)

    def oracle(self) -> dict[str, Any]:
        self.x = self.sim.expected(self.include, self.exclude)
        return self.x

    def user_id(self, address: str) -> int:
        """The enabled account with this e-mail, as the oracle's ``access`` picks it."""
        rows = [u for u in self.x["users"] if (u["email"] or "").lower() == address.lower()]
        rows.sort(key=lambda u: (u["status"] == "ENABLED", u["id"]), reverse=True)
        return rows[0]["id"]

    def pages_in(self, space_id: int) -> list[int]:
        return sorted(int(p) for p, page in self.x["pages"].items() if page["space"] == space_id)

    def faults(self, *rules: dict[str, Any]) -> None:
        self.sim.call("DELETE", "/_sim/faults")
        self.sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})
        self._fault_rules = list(rules)

    def clear_faults(self) -> None:
        """Removes the faults, failing when none fired: a test whose fault the connector never reached proves
        nothing."""
        fired = self.sim.call("GET", "/_sim/faults/log") or []
        rules, self._fault_rules = self._fault_rules, []
        self.sim.call("DELETE", "/_sim/faults")
        assert not rules or fired, f"no injected fault fired, so the test proves nothing: {rules}"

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
        """Trigger a run and wait for the product to record its end; the outcome it recorded. A run the platform
        had queued already is waited out first, so the run asked for is the one that ends last."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not queued_retries:
                raise
            await self._ended_after(before)
            return await self._run(trigger, queued_retries=queued_retries - 1)
        return await self._ended_after(before)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def _query(self, neo4j: str, arango: str) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            return list(await self.graph.execute_query(arango, bind_vars=params) or [])
        return list(await self.graph.client.execute_query(neo4j, params) or [])

    async def records(self) -> list[dict[str, Any]]:
        """Live records of the connector; placeholders left out."""
        rows = await self._query(
            "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
            "r.recordName AS recordName, r.recordType AS recordType, r.isDeleted AS isDeleted, "
            "r.isPlaceholder AS isPlaceholder, r.indexingStatus AS indexingStatus, "
            "r.externalRevisionId AS externalRevisionId",
            "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: r.externalRecordId, "
            "recordName: r.recordName, recordType: r.recordType, isDeleted: r.isDeleted, "
            "isPlaceholder: r.isPlaceholder, indexingStatus: r.indexingStatus, "
            "externalRevisionId: r.externalRevisionId}")
        return [r for r in rows if not r.get("isDeleted") and not r.get("isPlaceholder")]

    async def record_groups(self) -> set[str]:
        rows = await self._query(
            "MATCH (g:RecordGroup {connectorId: $c}) RETURN g.externalGroupId AS externalGroupId, "
            "g.isDeletedAtSource AS gone",
            "FOR g IN recordGroups FILTER g.connectorId == @c RETURN {externalGroupId: g.externalGroupId, "
            "gone: g.isDeletedAtSource}")
        return {str(g["externalGroupId"]) for g in rows if not g.get("gone")}

    async def record_of(self, ext: str) -> dict[str, Any] | None:
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    # ---- the comparison --------------------------------------------------------------------------------

    def scope(self) -> dict[str, dict[str, Any]]:
        """External record id -> what Drupal Wiki says about it: ``name``, ``space``, ``in_scope`` (the sync must hold
        it), ``readers`` (lower-case e-mails of enabled accounts)."""
        email_of = {u["id"]: (u["email"] or "").lower() for u in self.x["users"] if u["status"] == "ENABLED"}
        out: dict[str, dict[str, Any]] = {}
        for pid, page in self.x["pages"].items():
            out[f"page:{pid}"] = {"name": page["title"], "space": page["space"], "in_scope": True,
                                  "shared_into": page["shared_into"],
                                  "readers": {email_of[r] for r in page["readers"] if email_of.get(r)}}
        for aid, att in self.x["attachments"].items():
            page = out[f"page:{att['page']}"]
            out[f"attachment:{aid}"] = {**page, "name": att["fileName"], "in_scope": self.attachment_in(att)}
        return out

    def _granted_by_membership(self) -> dict[int, tuple[set[int], set[str]]]:
        """Protected space -> (enabled accounts holding a role on it, directly or through a group; the e-mails the
        connector grants it: everyone its member query names, by e-mail, but an e-mail whose every account is blocked,
        and the enabled members of member groups; connector.py `_build_space_permissions`, `_sync_groups`)."""
        users = self.x["users"]
        enabled_emails = {(u["email"] or "").lower() for u in users if u["status"] == "ENABLED" and u["email"]}
        enabled_ids = {u["id"] for u in users if u["status"] == "ENABLED" and u["email"]}
        email_of = {u["id"]: (u["email"] or "").lower() for u in users}
        out: dict[int, tuple[set[int], set[str]]] = {}
        for sid, space in self.x["spaces"].items():
            if space["accessStatus"] in OPEN:
                continue
            answer = self.sim.members(int(sid), required=False)
            if answer is None:
                out[int(sid)] = self.granted.get(int(sid), (set(), set()))
                continue
            members, groups = answer
            emails = {(m.get("email") or "").lower() for m in members} & enabled_emails
            holders = {m["id"] for m in members} & enabled_ids
            for g in groups:
                holders |= {u for u in self.x["groups"].get(str(g), []) if u in enabled_ids}
            out[int(sid)] = (holders, emails | {email_of[u] for u in holders})
        self.granted = out
        return out

    def _open(self, prober: Prober, record_id: str) -> int:
        """The status of opening a record as ``prober``; a rate limit or a busy stack is waited out and an expired
        login renewed."""
        status = 0
        u = prober.user
        for attempt in range(8):
            try:
                resp = requests.get(f"{u.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=u.headers,
                                    timeout=u.timeout)
            except requests.RequestException:
                # A busy stack can leave a request unanswered: ask again rather than call it a difference.
                time.sleep(min(2 ** attempt, 20))
                continue
            status = resp.status_code
            if status == 401:
                u.token = log_in(u.base_url, u.email, u.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(prober: Prober, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (prober.email, record_id), await asyncio.to_thread(self._open, prober, record_id)

        return dict(await asyncio.gather(*(one(p, r["id"]) for r in records for p in self.people.values())))

    async def differences(self) -> list[dict[str, Any]]:
        self.oracle()
        scope = self.scope()
        spaces = self.x["spaces"]
        granted = self._granted_by_membership()
        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        for ext, item in scope.items():
            if item["in_scope"] and ext not in by_external:
                problems.append({"type": "MISSING", "item": item["name"], "id": ext})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "item": recs[0]["recordName"], "id": ext})
        missing_spaces = set(spaces) - await self.record_groups()
        if missing_spaces:
            problems.append({"type": "SPACE", "missing": sorted(missing_spaces, key=int)})
        opened = await self._who_opens(records)
        report: dict[str, Counter] = {p.email: Counter() for p in self.people.values()}
        for record in records:
            item = scope.get(record["externalRecordId"])
            for prober in self.people.values():
                status = opened[(prober.email, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": prober.email, "item": record["recordName"],
                                     "status": status})
                    continue
                can_open = status == 200
                report[prober.email]["pipeshub"] += can_open
                if item is None or not item["in_scope"]:
                    if can_open:
                        problems.append({"type": "STALE", "user": prober.email, "item": record["recordName"],
                                         "id": record["externalRecordId"],
                                         "why": "gone from the wiki" if item is None else "outside the filters"})
                    continue
                source_can = prober.email in item["readers"]
                if can_open and not source_can:
                    space = spaces[str(item["space"])]
                    holders, emails = granted.get(item["space"], (set(), set()))
                    enabled = any((u["email"] or "").lower() == prober.email and u["status"] == "ENABLED"
                                  for u in self.x["users"])
                    kind = ("LEAK_BLOCKED" if space["accessStatus"] in OPEN and not enabled
                            else "LEAK" if space["accessStatus"] in OPEN or prober.email not in emails
                            else "LEAK_MEMBER_NOT_READER" if self.user_id(prober.email) in holders
                            else "LEAK_SAME_EMAIL")
                    problems.append({"type": kind, "user": prober.email, "item": item["name"],
                                     "id": record["externalRecordId"], "space": item["space"]})
                elif source_can and not can_open:
                    home_reads = prober.email in self._readers_of(item["space"])
                    problems.append({"type": "DENIED" if home_reads or not item["shared_into"] else "DENIED_SHARE",
                                     "user": prober.email, "item": item["name"], "id": record["externalRecordId"],
                                     "status": status})
        for prober in self.people.values():
            report[prober.email]["wiki"] = sum(1 for ext, i in scope.items()
                                               if i["in_scope"] and prober.email in i["readers"] and ext in by_external)
        self.last_report = {e.split("@")[0]: dict(c) for e, c in report.items()}
        problems += [{"type": "SIM_GAP", **g} for g in self.sim.gaps()]
        return problems

    def _readers_of(self, space_id: int) -> set[str]:
        email_of = {u["id"]: (u["email"] or "").lower() for u in self.x["users"] if u["status"] == "ENABLED"}
        space = self.x["spaces"].get(str(space_id)) or self.x["unsynced_spaces"].get(str(space_id)) or {}
        return {email_of[r] for r in space.get("readers", []) if email_of.get(r)}

    async def assert_matches_source(self, label: str, *, allow: Iterable[str] = tuple(KNOWN),
                                    settle: bool = True) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records Drupal Wiki lets them read, and nothing is missing, stale or
        stored twice. Problems whose type is in ``allow`` (by default the known ones) do not fail; all problems
        found are returned for the test to assert on."""
        allowed = set(allow)
        deadline = time.monotonic() + (SETTLE_TIMEOUT_SEC if settle else 0)
        while True:
            found = await self.differences()
            problems = [p for p in found if p["type"] not in allowed]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / wiki reads): %s; differences by type: %s", label,
                    self.last_report, dict(Counter(p["type"] for p in found)))
        assert not problems, (
            f"{label}: PipesHub differs from Drupal Wiki in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}")
        return found


def of_type(problems: list[dict[str, Any]], *types: str) -> list[dict[str, Any]]:
    return [p for p in problems if p["type"] in types]


# ---- the people ------------------------------------------------------------------------------------------


DIRECT = "a direct member of a protected space"
VIA_GROUP = "reads a protected space only through a group"
NO_READER = "holds a role on a protected space without Reader"
BLOCKED = "a blocked account"
SAME_EMAIL = "an enabled account whose blocked old account has the same e-mail"
NO_PROTECTED = "reads no protected space"
# How many of each kind are probed; the candidates are tried in order, and one with an unknown password is skipped.
QUOTA = {DIRECT: 4, VIA_GROUP: 3, NO_READER: 2, BLOCKED: 3, SAME_EMAIL: 1, NO_PROTECTED: 3}


def _pick_people(x: dict[str, Any], sim: DrupalWikiSim) -> dict[str, str]:
    """E-mail -> why this person is probed, chosen from the generated wiki by rule so a new seed still covers every
    kind: the sync account, members of protected spaces, people who read a space only through a group, people who hold
    a role without Reader, blocked people, the e-mail whose blocked old account holds a role, people who read no
    protected space, and someone who is nobody in the wiki."""
    users = x["users"]
    enabled = {u["id"]: u["email"].lower() for u in users if u["status"] == "ENABLED" and u["email"]}
    spaces = x["spaces"]
    private = {int(s): set(sp["readers"]) for s, sp in spaces.items() if sp["accessStatus"] == "PRIVATE"
               and sp["type"] == "BASIC"}
    picked: dict[str, str] = {enabled[x["token_user"]]: "the sync account"}

    def take(ids: Iterable[int], why: str) -> None:
        for uid in sorted(ids):
            address = enabled.get(uid)
            if address and address not in picked and is_example(address):
                picked[address] = why

    direct: set[int] = set()
    via_group: set[int] = set()
    role_no_reader: set[int] = set()
    for sid, readers in private.items():
        members, _groups = sim.members(sid)
        member_ids = {m["id"] for m in members}
        direct |= readers & member_ids
        via_group |= readers - member_ids
        role_no_reader |= member_ids - readers
    readers_any = set().union(*private.values())
    take(role_no_reader, NO_READER)
    take(direct - {x["token_user"]}, DIRECT)
    take(via_group - direct, VIA_GROUP)
    blocked = {u["email"].lower() for u in users if u["status"] == "DISABLED" and u["email"]}
    for address in sorted(blocked - set(enabled.values())):
        if is_example(address):
            picked[address] = BLOCKED
    for address in sorted(blocked & set(enabled.values())):
        picked.setdefault(address, SAME_EMAIL)
    take(set(enabled) - readers_any, NO_PROTECTED)
    picked[OUTSIDER] = "nobody in the wiki"
    return picked


def _has_credentials(address: str) -> bool:
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        return client[MONGO_DB_NAME].userCredentials.count_documents({"email": address}) > 0
    finally:
        client.close()


def account(client: PipeshubClient, address: str, name: str) -> SecondUser | None:
    """A logged-in PipesHub account with this e-mail (connector permissions are keyed by it): one that signs in with
    the suite's password, else a new one. None when it has a password this suite does not know, which it never
    overwrites: on a shared stack someone else signs in with it. Kept after the session, as the other simulator
    suites do: a deleted e-mail cannot join the org again."""
    assert is_example(address), f"{address} is not under a reserved example domain"
    for attempt in range(6):
        try:
            try:
                token = log_in(client.base_url, address, client.timeout_seconds)
            except (requests.HTTPError, RuntimeError) as exc:
                if "429" in str(exc):
                    raise
                token = None
            if token:
                graph_user = _wait_for_graph_user(client, address)
                return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                                  email=address, token=token, base_url=client.base_url,
                                  timeout=client.timeout_seconds)
            if _has_credentials(address):
                logger.warning("%s already has a password this suite does not know; not probed", address)
                return None
            return source_user_account(client, address, name)
        except (RuntimeError, requests.HTTPError) as exc:
            if "429" not in str(exc) or attempt == 5:
                raise
            time.sleep(20 * (attempt + 1))
    raise AssertionError("unreachable")


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def drupal_wiki_sim() -> DrupalWikiSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Drupal Wiki simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = DrupalWikiSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def drupal_wiki_sim_people(drupal_wiki_sim: DrupalWikiSim, pipeshub_client: PipeshubClient) -> dict[str, Prober]:
    """A logged-in account for each probed person (``_pick_people``)."""
    pipeshub_client._ensure_access_token()
    drupal_wiki_sim.reset()
    picked = _pick_people(drupal_wiki_sim.expected(), drupal_wiki_sim)
    people: dict[str, Prober] = {}
    for address, why in picked.items():
        if sum(p.why == why for p in people.values()) >= QUOTA.get(why, 1):
            continue
        user = account(pipeshub_client, address, f"Drupal Wiki sim {address.split('@')[0]}")
        if user is not None:
            people[address] = Prober(address, user, why)
    logger.info("Probed people: %s", {a: p.why for a, p in people.items()})
    assert len(people) >= 15, f"only {len(people)} people could be probed: {sorted(people)}"
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def drupal_wiki_world(drupal_wiki_sim: DrupalWikiSim, drupal_wiki_sim_people: dict[str, Prober],
                            pipeshub_client: PipeshubClient, graph_provider: Any) -> AsyncGenerator[DrupalWikiWorld, None]:
    world = DrupalWikiWorld(drupal_wiki_sim, pipeshub_client, graph_provider, drupal_wiki_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
