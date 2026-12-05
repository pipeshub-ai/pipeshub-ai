# pyright: ignore-file

"""Zendesk against the connectors-simulator: an account the test owns, and who may read what.

The simulator answers Zendesk's Support API, its Help Center API, OAuth and the attachment hosts of one account
(``acme.zendesk.com``). The connector builds every URL from the subdomain (``https://{subdomain}.zendesk.com``) and
PipesHub gives it no endpoint setting, so the stack puts a TLS front under that name in front of the simulator and the
PipesHub container trusts the run's CA (deployment/docker-compose/integration/docker-compose.integration.zendesk-sim.yml).
This process drives the simulator through its control API on the published port (``ZENDESK_SIM_URL``).

The connector signs in with the access token the simulator pre-registers for the account's admin
(sim_instances.OAUTH), written where the app keeps connector credentials (helper/oauth_token_helper.py), as the live
zendesk suite does with a token it mints.

Each test loads an account, creates a connector for it, syncs, changes the account and syncs again. After a sync the
simulator's oracle (``/_sim/zendesk/expected``: Zendesk's own ticket and Help Center visibility rules) says who may
read each ticket and article. Each person of the account is a PipesHub account with the same e-mail, logged in, and
opens every record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the check search and chat rely on).
The differences:

  LEAK          a person opens a record Zendesk does not let them read
  DENIED        Zendesk lets a person read a ticket or a public article, but PipesHub refuses them
  MISSING       a ticket, attachment or article inside the sync's scope has no live record
  STALE         a record someone can still open of something gone or outside the sync's scope
  ORPHAN        a live record of such a thing that nobody can open
  DUPLICATE     two live records for one thing
  PARENT        a record filed under another group or section than Zendesk's
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
  SIM_UNMODELED / SIM_SPEC  the connector sent a request the simulator does not model, or a request or response
                broke Zendesk's OpenAPI documents: the comparison would prove nothing

The connector's scope (connector.py) is part of the rules: it syncs tickets that are not deleted, the files of their
public comments (an inline image is embedded in the comment instead), published Help Center articles with no user
segment and their files. Internal notes and their files stay in Zendesk by design. A segmented article is readable by
its segment in Zendesk and is not synced: ``KNOWN_GAPS`` tolerates that difference here, and
zendesk_sim_access_test pins it with a strict xfail.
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
from connectors.zendesk.sim_instances import OAUTH, OUTSIDER, PEOPLE, desk
from helper.oauth_token_helper import inject_access_token
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import (  # type: ignore[import-not-found]
    PipeshubClient,
    PipeshubClientError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("zendesk-sim")

CONNECTOR_TYPE = "Zendesk"
SIM_URL_ENV = "ZENDESK_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("ZENDESK_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("ZENDESK_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 6
# Zendesk's own paths: injected faults match only these, so a simulator sharing its fault file with others (one data
# directory) faults no one else's routes, and this suite clears only rules on them.
ZENDESK_PATHS = ("^/api/v2/", "^/oauth/")
FAULT_TAG = "zendesk_sim suite fault"
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
NOT_INDEXED = "AUTO_INDEX_OFF"
UNASSIGNED = "unassigned_tickets"

# Differences from Zendesk the product is allowed to show:
# - segmented-article: a segmented article is readable by its segment in Zendesk and never synced (connector.py
#   ``_is_article_in_scope``). Pinned by a strict xfail in zendesk_sim_access_test, so the entry goes when the connector
#   syncs segmented articles.
# - public-article-gate: Zendesk shows a public Help Center article to anyone, signed in or not. A PipesHub team
#   connector shows its records only to the people it registers (the connector gate, docs/connectors/06-permissions.md):
#   the connector lists agents and admins only and reaches an end user through the tickets of theirs it syncs, so a
#   person with no Zendesk account, a deleted one, a suspended end user and an end user none of whose tickets is
#   synced are outside it. By design of the product and of the connector's scope.
KNOWN_GAPS = frozenset({"DENIED:segmented-article", "DENIED:public-article-gate"})


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(path_regex: str, code: int = 503, method: str | None = "GET", **trigger: Any) -> dict[str, Any]:
    """A simulator fault rule on a Zendesk path: matching requests answer ``code`` in Zendesk's error body."""
    assert path_regex.startswith(ZENDESK_PATHS), f"fault only Zendesk's own paths ({ZENDESK_PATHS}): {path_regex}"
    rule: dict[str, Any] = {"match": {"path_regex": path_regex},
                            "effect": {"type": "status", "code": code, "message": FAULT_TAG}}
    if method:
        rule["match"]["method"] = method
    if trigger:
        rule["trigger"] = trigger
    return rule


def group_filter(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"group_ids": {"operator": operator, "type": "list", "value": [str(v) for v in values]}}


def date_filter(after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it or a proxy hiccups (429, 502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {s}" in str(exc) for s in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


def ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


class Scope:
    """What the connector's sync filters let in: groups (``group_ids``) and dates (created, modified)."""

    def __init__(self, sync_filters: dict[str, Any] | None = None) -> None:
        f = sync_filters or {}
        groups = f.get("group_ids") or {}
        self.groups = {str(v) for v in groups.get("value") or []}
        self.groups_out = groups.get("operator") == "not_in"
        self.created = self._range(f.get("created"))
        self.modified = self._range(f.get("modified"))

    @staticmethod
    def _range(spec: dict[str, Any] | None) -> tuple[int | None, int | None] | None:
        if not spec:
            return None
        value = spec.get("value") or {}
        return value.get("start"), value.get("end")

    @staticmethod
    def _within(at: int | None, rng: tuple[int | None, int | None] | None) -> bool:
        if rng is None or at is None:
            return True
        return not ((rng[0] is not None and at < rng[0]) or (rng[1] is not None and at > rng[1]))

    def dates(self, created: int | None, updated: int | None) -> bool:
        return self._within(created, self.created) and self._within(updated, self.modified)

    def group(self, group_id: int | None, live_groups: set[int]) -> bool:
        if not self.groups:
            return True
        # A ticket whose group is gone or missing is filed under Unassigned; the filter compares the ticket's own id.
        key = str(group_id) if group_id else UNASSIGNED
        return (key not in self.groups) if self.groups_out else (key in self.groups)


def is_embedded_image(attachment: dict[str, Any]) -> bool:
    return bool(attachment.get("inline")) and str(attachment.get("content_type", "")).startswith("image/")


def wanted_records(expected: dict[str, Any], scope: Scope, dates: dict[str, tuple[int, int]]) -> dict[str, dict[str, Any]]:
    """External record id -> what a complete sync holds for it: its kind, its folder and who may read it."""
    out: dict[str, dict[str, Any]] = {}
    live_groups = {g["id"] for g in expected["groups"] if not g["deleted"]}
    for t in expected["tickets"]:
        if t["deleted"] or not scope.group(t["group_id"], live_groups) or not scope.dates(*dates.get(str(t["id"]), (None, None))):
            continue
        folder = f"group_{t['group_id']}" if t["group_id"] in live_groups else UNASSIGNED
        out[str(t["id"])] = {"kind": "ticket", "folder": folder, "readers": set(t["readers"]), "ticket": t}
        for c in t["comments"]:
            if not c["public"]:
                continue
            for a in c["attachments"]:
                if a["deleted"] or is_embedded_image(a):
                    continue
                out[f"ticket_{t['id']}_comment_{c['id']}_attachment_{a['id']}"] = {
                    "kind": "ticket-file", "folder": folder, "readers": set(t["readers"]), "ticket": t}
    for a in expected["articles"]:
        if a["draft"] or not scope.dates(*dates.get(f"article_{a['id']}", (None, None))):
            continue
        info = {"kind": "article", "folder": f"section_{a['section_id']}", "readers": set(a["readers"]),
                "public": a["public"], "segmented": a["segmented"], "article": a}
        out[f"article_{a['id']}"] = info
        for f in a["attachments"]:
            if not (f["inline"] and str(f.get("name", "")).lower().endswith((".png", ".jpg", ".jpeg", ".gif"))):
                out[f"article_{a['id']}_attachment_{f['id']}"] = {**info, "kind": "article-file"}
    return out


class ZendeskSim:
    """The simulator's control API (``/_sim/...``, never faulted) and, for reading dates, its Zendesk API."""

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

    def load(self, account: dict[str, Any], behaviours: dict[str, Any] | None = None) -> dict[str, Any]:
        self.clear_faults()
        self.call("DELETE", "/_sim/zendesk/behaviours")
        if behaviours:
            self.call("PUT", "/_sim/zendesk/behaviours", behaviours)
        result = self.call("PUT", "/_sim/zendesk/scenario", account)
        assert result.get("status") == "loaded", result
        self.call("POST", "/_sim/zendesk/stats/reset")
        return self.expected()

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/zendesk/expected")

    def api(self, path: str) -> dict[str, Any]:
        """A read of Zendesk's API as the account's admin (the simulator serves its own address as the account)."""
        resp = self.http.get(f"{self.base_url}{path}", headers={"Authorization": f"Bearer {OAUTH['access_token']}"},
                             timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def dates(self) -> dict[str, tuple[int, int]]:
        """(created, updated) in ms of every ticket (by id) and article (``article_<id>``)."""
        out: dict[str, tuple[int, int]] = {}
        expected = self.expected()
        for t in expected["tickets"]:
            if not t["deleted"]:
                body = self.api(f"/api/v2/tickets/{t['id']}.json")["ticket"]
                out[str(t["id"])] = (ms(body["created_at"]), ms(body["updated_at"]))
        for a in expected["articles"]:
            body = self.api(f"/api/v2/help_center/articles/{a['id']}.json")["article"]
            out[f"article_{a['id']}"] = (ms(body["created_at"]), ms(body["updated_at"]))
        return out

    # ---- faults: the fault file may be shared with other simulators, so only this suite's rules are touched ----

    def _others(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The fault file, and the rules in it that are not this suite's: a rule is this suite's when it matches
        Zendesk's own paths (every rule ``set_faults`` writes does)."""
        current = self.call("GET", "/_sim/faults")
        rules = current.get("rules") or []
        return current, [r for r in rules
                         if not str((r.get("match") or {}).get("path_regex") or "").startswith(ZENDESK_PATHS)]

    def set_faults(self, *rules: dict[str, Any]) -> None:
        for rule in rules:
            assert str(rule["match"]["path_regex"]).startswith(ZENDESK_PATHS), f"not a Zendesk path: {rule}"
        self._armed_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        _, others = self._others()
        self.call("PUT", "/_sim/faults", {"enabled": True, "rules": others + list(rules)})

    def clear_faults(self) -> None:
        current, others = self._others()
        if len(others) != len(current.get("rules") or []):
            self.call("PUT", "/_sim/faults", {"enabled": bool(current.get("enabled")) and bool(others), "rules": others})

    def faults_fired(self) -> list[dict[str, Any]]:
        """The faults served on Zendesk's paths since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if str(e.get("path", "")).startswith(("/api/v2/", "/oauth/")) and str(e.get("at", "")) >= self._armed_at]


class ZendeskWorld:
    """One test's account, its connector, and the comparison between them."""

    def __init__(self, sim: ZendeskSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.connector_id: str | None = None
        self.keys: dict[str, dict[str, int]] = {}
        self.scope = Scope()
        self.last_report: dict[str, dict[str, int]] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, account: dict[str, Any] | None = None, *, sync_filters: dict[str, Any] | None = None,
                    indexing: dict[str, Any] | None = None, behaviours: dict[str, Any] | None = None,
                    enable: bool = True) -> str | None:
        """Loads the account, creates a connector signed in as its admin (manual indexing unless ``indexing`` says
        otherwise: these tests are about who sees what, and an indexing run per record would only slow them) and,
        unless ``enable`` is False, runs its first sync; returns that sync's outcome."""
        self.keys = self.sim.load(account or desk(), behaviours)["keys"]
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Zendesk (it-zendesk) {uuid.uuid4().hex[:8]}",
            scope="team", config={"auth": {"subdomain": (account or desk())["subdomain"]}}, auth_type="OAUTH",
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        inject_access_token(self.connector_id, OAUTH["access_token"])
        self.set_filters(sync_filters, indexing)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        filters = {"sync": {"values": sync_filters or {}}, "indexing": {"values": indexing or MANUAL_INDEXING}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))
        self.scope = Scope(sync_filters)

    async def enable(self) -> str | None:
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        stats = self.sim.call("GET", "/_sim/zendesk/stats")
        assert stats["total_calls"] > 0, (
            f"the connector never called the Zendesk simulator (sync outcome {outcome}, stats {str(stats)[:300]})")
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None,
                             indexing: dict[str, Any] | None = None) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome of
        the sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, indexing)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        try:
            self.sim.clear_faults()
            self.sim.call("DELETE", "/_sim/zendesk/behaviours")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if os.getenv("ZENDESK_SIM_KEEP_CONNECTOR") == "1":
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

    def key(self, kind: str, key: str) -> int:
        return int(self.keys[kind][key])

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        result = self.sim.call("POST", "/_sim/zendesk/ops", list(ops))
        self.keys = self.sim.expected()["keys"]
        return result["results"]

    def behaviours(self, values: dict[str, Any]) -> None:
        self.sim.call("PUT", "/_sim/zendesk/behaviours", values)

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
        """Trigger a run and wait for the product to record its end; return the outcome it recorded. When the
        platform has a sync of this connector queued already, that one is waited out and this one triggered after it,
        so the run asked for (full or not) is the one that ends last."""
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
        return await self._run(lambda: self.client.resync_connector(
            self.connector_id, full_sync=full, connector_name=CONNECTOR_TYPE))

    async def records(self) -> list[dict[str, Any]]:
        """The connector's live records."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, externalGroupId: r.externalGroupId, recordName: r.recordName, "
                "isDeleted: r.isDeleted, indexingStatus: r.indexingStatus, version: r.version}", bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.externalGroupId AS externalGroupId, r.recordName AS recordName, r.isDeleted AS isDeleted, "
                "r.indexingStatus AS indexingStatus, r.version AS version", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def record_for(self, external_id: str) -> dict[str, Any] | None:
        return next((r for r in await self.records() if r["externalRecordId"] == external_id), None)

    async def holdings(self) -> dict[str, set[str]]:
        """What PipesHub holds and grants: the live external ids, and for each person the external ids they open."""
        records = await self.records()
        opened = await self._who_opens(records)
        out: dict[str, set[str]] = {"records": {r["externalRecordId"] for r in records}}
        for email in self.people:
            out[email] = {r["externalRecordId"] for r in records if opened[(email, r["id"])] == 200}
        return out

    async def assert_holdings_kept(self, before: dict[str, set[str]], label: str) -> None:
        """Nothing was removed and nobody lost access: what a sync that could not read must leave behind."""
        after = await self.holdings()
        lost = {who: sorted(before[who] - after.get(who, set())) for who in before}
        lost = {who: v for who, v in lost.items() if v}
        assert not lost, f"{label}: PipesHub dropped what it could not re-read: {lost}"

    # ---- the comparison --------------------------------------------------------------------------------

    def _open(self, user: SecondUser, record_id: str) -> int:
        """The status of opening a record as ``user``; a rate limit or a 5xx is waited out and an expired login
        renewed."""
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

        pairs = [(email, user, r["id"]) for r in records for email, user in self.people.items()]
        return dict(await asyncio.gather(*(one(*pair) for pair in pairs)))

    async def differences(self) -> list[dict[str, Any]]:
        """Every way PipesHub differs from Zendesk for the probed people, in the sync filters' scope."""
        expected = self.sim.expected()
        dates = self.sim.dates() if (self.scope.created or self.scope.modified) else {}
        wanted = wanted_records(expected, self.scope, dates)
        # One person per address: a deleted user's address given to a new account is that account's (the latest).
        by_email = {u["email"].lower(): u for u in sorted(expected["users"], key=lambda u: u["id"]) if u["email"]}
        user_id = {email: u["id"] for email, u in by_email.items()}
        # People a public article reaches in Zendesk but not through PipesHub's connector gate (KNOWN_GAPS).
        # An end user reaches the connector only through a ticket of theirs it syncs (end users are never listed).
        reaches = {uid for want in wanted.values() if want["kind"] == "ticket" for uid in want["readers"]}
        gated = {email for email, u in by_email.items()
                 if not u["active"] or (u["role"] == "end-user" and (u["suspended"] or u["id"] not in reaches))}
        records = await self.records()
        by_ext: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_ext[record["externalRecordId"]].append(record)
        problems: list[dict[str, Any]] = []
        for ext, want in wanted.items():
            if want.get("segmented"):
                continue
            found = by_ext.get(ext, [])
            if not found:
                problems.append({"type": "MISSING", "kind": want["kind"], "record": ext})
                continue
            if len(found) > 1:
                problems.append({"type": "DUPLICATE", "record": ext, "records": len(found)})
            if found[0].get("externalGroupId") != want["folder"] and want["kind"] in ("ticket", "article"):
                problems.append({"type": "PARENT", "record": ext, "is": found[0].get("externalGroupId"),
                                 "should": want["folder"]})
        opened = await self._who_opens(records)
        report: dict[str, Counter] = {email: Counter() for email in self.people}
        for ext, recs in by_ext.items():
            want = wanted.get(ext)
            if want is None or want.get("segmented"):
                seen_by = sorted(e for r in recs for e in self.people if opened[(e, r["id"])] == 200)
                problems.append({"type": "STALE" if seen_by else "ORPHAN", "record": ext,
                                 "name": recs[0].get("recordName"), "opened_by": seen_by})
                continue
            for email in self.people:
                status = opened[(email, recs[0]["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": email, "record": ext, "status": status})
                    continue
                uid = user_id.get(email)
                may = (uid in want["readers"]) if uid is not None else bool(want.get("public"))
                finds = status == 200
                report[email]["pipeshub"] += finds
                if may and not finds and want.get("public") and (uid is None or email in gated):
                    problems.append({"type": "DENIED:public-article-gate", "user": email, "record": ext})
                elif finds != may:
                    problems.append({"type": ("LEAK" if finds else "DENIED") + ":" + self._why(want, email),
                                     "user": email, "record": ext, "name": recs[0].get("recordName")})
        for ext, want in wanted.items():
            for email in self.people:
                uid = user_id.get(email)
                may = (uid in want["readers"]) if uid is not None else bool(want.get("public"))
                report[email]["zendesk"] += may
                if may and want.get("segmented"):
                    problems.append({"type": "DENIED:segmented-article", "user": email, "record": ext})
        self.last_report = {e.split("@")[0]: dict(c) for e, c in report.items()}
        problems += [{"type": "SIM_UNMODELED", **e} for e in self.sim.call("GET", "/_sim/zendesk/unmodeled") or []]
        problems += [{"type": "SIM_SPEC", **e} for e in self.sim.call("GET", "/_sim/zendesk/spec-problems") or []]
        return problems

    @staticmethod
    def _why(want: dict[str, Any], email: str) -> str:
        """The kind of record a LEAK or a DENIED is about: the rule to look at."""
        if want["kind"].startswith("article"):
            return "public-article"
        t = want["ticket"]
        side = "-internal-only" if not t["public"] else ""
        return f"{want['kind']}{side}"

    async def assert_matches_source(self, label: str, *, allow: Callable[[dict[str, Any]], bool] | None = None,
                                    ) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records Zendesk lets them read, and nothing is missing, stale,
        stored twice or filed elsewhere, but for KNOWN_GAPS. ``allow(problem)`` names known differences a test
        asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences()
            problems = [p for p in found if p["type"] not in KNOWN_GAPS and not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / Zendesk may read, in scope): %s", label, self.last_report)
        tolerated = Counter(p["type"] for p in found if p["type"] in KNOWN_GAPS)
        if tolerated:
            logger.info("%s: known gaps tolerated: %s", label, dict(tolerated))
        assert not problems, (
            f"{label}: PipesHub differs from Zendesk in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def _connector_indexing_models_configured() -> None:
    """The connectors' autouse model check, overridden for this suite's modules (each imports this): it indexes
    nothing it reads back (manual indexing, or only the status of a record queued for indexing), so it needs no AI
    model, and the zendesk conftest's check (the live suite reuses the admin's models) would fail a run of this suite
    alone on a stack with none."""


@pytest.fixture(scope="session")
def zendesk_sim() -> ZendeskSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Zendesk simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = ZendeskSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def zendesk_sim_people(zendesk_sim: ZendeskSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A logged-in PipesHub account for every person of the accounts with an address, and for the outsider. Kept after
    the session, as the other simulator suites do: a deleted email cannot join the org again."""
    del zendesk_sim
    pipeshub_client._ensure_access_token()
    return {email: source_user_account(pipeshub_client, email, email.split("@")[0].title()) for email in PEOPLE}


@pytest_asyncio.fixture(loop_scope="session")
async def zendesk_world(
    zendesk_sim: ZendeskSim,
    zendesk_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[ZendeskWorld, None]:
    world = ZendeskWorld(zendesk_sim, pipeshub_client, graph_provider, zendesk_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()


__all__ = ["OUTSIDER", "ZendeskWorld", "date_filter", "fault", "group_filter", "succeeded", "zendesk_sim",
           "zendesk_sim_people", "zendesk_world"]
