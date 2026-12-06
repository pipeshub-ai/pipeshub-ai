# pyright: ignore-file

"""Personal connectors against the connectors-simulator: what the five ``*_personal_sim`` suites share.

A personal connector shows its records to its creator and to nobody else. So here the creator is an ordinary member
(``CREATOR``), not the admin, and every other probed account is expected to read nothing: the admin, the person whose
address owns the account at the source, and the people the source itself shares things with. At least ``MIN_OTHERS``
of them are probed. After a sync:

  MISSING    an item the connected account reads, inside the filters, has no live record
  STALE      a live record of an item that is gone or outside the filters
  DUPLICATE  two live records for one item
  DENIED     the creator cannot open a record
  LEAK       anybody else opens a record, or the knowledge hub lists something of the connector for them
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from helper.clients.connectors_client import ConnectorOAuthConfigsClient
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in, source_user_account
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

logger = logging.getLogger("personal-sim")

DOMAIN = "simcorp.example.com"
CREATOR = f"psim-creator@{DOMAIN}"
ADMIN = "admin"
MIN_OTHERS = 15
SYNC_TIMEOUT_SEC = int(os.getenv("PERSONAL_SIM_SYNC_TIMEOUT_SEC", "600"))
SETTLE_TIMEOUT_SEC = int(os.getenv("PERSONAL_SIM_SETTLE_TIMEOUT_SEC", "90"))
INDEX_WAIT_SEC = 180
NOT_INDEXED = "AUTO_INDEX_OFF"
MANUAL = {"enable_manual_sync": True}

_accounts: dict[str, SecondUser] = {}


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def patiently(call: Callable[[], Any], attempts: int = 8) -> Any:
    """An API call, retried while the stack rate-limits it (429) or a proxy has a moment (502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except (PipeshubClientError, RuntimeError, requests.HTTPError) as exc:
            if not any(code in str(exc) for code in ("429", "502", "503")) or attempt == attempts - 1:
                raise
            time.sleep(min(5 * (attempt + 1), 30))
    return None


def account(admin: PipeshubClient, email: str) -> SecondUser:
    """A logged-in PipesHub account with this email, made once per session and kept."""
    email = email.lower()
    if email not in _accounts:
        _accounts[email] = patiently(lambda: source_user_account(admin, email, f"IT {email.split('@')[0]}"))
    return _accounts[email]


class UserClient(PipeshubClient):
    """The connectors API as one ordinary user."""

    def __init__(self, user: SecondUser) -> None:
        super().__init__(user.base_url, user.timeout)
        self.email = user.email

    def _fetch_access_token(self) -> None:
        self._access_token = patiently(lambda: log_in(self.base_url, self.email, self.timeout_seconds))
        self._token_claims = None
        self._set_token_expiry_from_token_response({})


def filter_values(values: dict[str, Any]) -> dict[str, Any]:
    """``{"name": bool}`` or an already spelt filter, as the config API takes it."""
    return {"values": {k: {"operator": "is", "type": "boolean", "value": v} if isinstance(v, bool) else v
                       for k, v in values.items()}}


class PersonalConnector:
    """One test's personal connector, created by ``CREATOR``, and the check of who sees its records."""

    def __init__(self, admin: PipeshubClient, graph: Any) -> None:
        self.admin = admin
        self.graph = graph
        self.creator = account(admin, CREATOR)
        self.client = UserClient(self.creator)
        self.others: dict[str, SecondUser | None] = {ADMIN: None}
        self.connector_id = ""
        self.report = ""

    # ---- set-up -----------------------------------------------------------------------------------------------

    def probe(self, emails: Iterable[str]) -> None:
        """People who must read nothing. The admin is always one; filler accounts make up ``MIN_OTHERS``."""
        admin_email = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").lower()
        for email in emails:
            if email.lower() not in (admin_email, CREATOR):
                self.others[email.lower()] = account(self.admin, email)
        for i in range(max(0, MIN_OTHERS - len(self.others))):
            email = f"psim-bystander-{i:02d}@{DOMAIN}"
            self.others[email] = account(self.admin, email)

    def oauth_app(self, connector_type: str, config: dict[str, Any]) -> str:
        """The id of an OAuth app the admin saved for the org: how a member gets one without their own."""
        resp = patiently(lambda: ConnectorOAuthConfigsClient(self.admin).create_config(
            connector_type, {"oauthInstanceName": f"psim-{uuid.uuid4().hex[:8]}", "config": config}))
        assert resp.status_code in (200, 201), f"saving the OAuth app: HTTP {resp.status_code} {resp.text[:300]}"
        body = resp.json().get("oauthConfig") or {}
        return str(body.get("_id") or body.get("id"))

    def create(self, connector_type: str, auth: dict[str, Any], *, sync: dict[str, Any] | None = None,
               indexing: dict[str, Any] | None = None) -> str:
        """Create the connector with its filters; the caller stores its token, then calls ``enable``."""
        created = patiently(lambda: self.client.create_connector(
            connector_type=connector_type, instance_name=f"{connector_type} (it-personal) {uuid.uuid4().hex[:8]}",
            scope="personal", config={"auth": auth}, auth_type="OAUTH"))
        self.connector_id = created.connector_id
        self.set_filters(sync=sync, indexing=indexing)
        return self.connector_id

    def set_filters(self, *, sync: dict[str, Any] | None = None, indexing: dict[str, Any] | None = None) -> None:
        filters = {"sync": {"values": sync or {}}, "indexing": filter_values(MANUAL if indexing is None else indexing)}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    def remove(self) -> None:
        if not self.connector_id or os.getenv("PERSONAL_SIM_KEEP_CONNECTOR") == "1":
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                patiently(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)
        self.connector_id = ""

    # ---- syncs ------------------------------------------------------------------------------------------------

    def _doc(self) -> dict[str, Any]:
        return patiently(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._doc().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(3)

    async def _run(self, trigger: Callable[[], Any]) -> str | None:
        await self._wait_idle()
        before = self._doc().get("lastSyncFinishedAtTimestamp") or 0
        patiently(trigger)
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._doc()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            assert time.monotonic() < deadline, f"no sync of {self.connector_id} ended in {SYNC_TIMEOUT_SEC}s"
            await asyncio.sleep(3)

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def change_filters(self, *, sync: dict[str, Any] | None = None,
                             indexing: dict[str, Any] | None = None) -> str | None:
        """Off, save, on again, as the UI does; the outcome of the run that follows."""
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))
        self.set_filters(sync=sync, indexing=indexing)
        return await self.enable()

    # ---- what PipesHub holds and who sees it ------------------------------------------------------------------

    async def records(self, norm: Callable[[str], str] = str) -> list[dict[str, Any]]:
        rows = await self.graph.fetch_records_by_type(self.connector_id, "")
        return [{"id": r.get("id") or r.get("_key"), "ext": norm(str(r.get("externalRecordId"))),
                 "name": r.get("recordName"), "type": r.get("recordType"), "indexing": r.get("indexingStatus"),
                 "revision": r.get("externalRevisionId"), "version": r.get("version"), "parent": r.get("externalParentId")}
                for r in rows or [] if not r.get("isDeleted") and not r.get("isPlaceholder")]

    async def by_ext(self, norm: Callable[[str], str] = str) -> dict[str, dict[str, Any]]:
        return {r["ext"]: r for r in await self.records(norm)}

    def _get(self, who: str, path: str, params: dict[str, Any] | None = None) -> requests.Response:
        """GET as ``who`` (CREATOR, ADMIN or a probed email); rate limits waited out, an expired login renewed."""
        for attempt in range(8):
            if who == ADMIN:
                base, headers = self.admin.base_url, self.admin._headers()
            else:
                user = self.creator if who == CREATOR else self.others[who]
                base, headers = user.base_url, user.headers
            resp = requests.get(f"{base}{path}", headers=headers, params=params, timeout=120)
            if resp.status_code == 401 and who != ADMIN:
                user.token = patiently(lambda user=user: log_in(user.base_url, user.email, user.timeout))
            elif resp.status_code == 429 or resp.status_code >= 500:
                time.sleep(min(2 ** attempt, 20))
            else:
                break
        return resp

    def open_status(self, who: str, record_id: str) -> int:
        return self._get(who, f"/api/v1/knowledgeBase/record/{record_id}").status_code

    def content(self, who: str, record_id: str) -> requests.Response:
        return self._get(who, f"/api/v1/knowledgeBase/stream/record/{record_id}")

    def listed(self, who: str) -> set[str]:
        """What the knowledge hub lists of this connector for ``who``."""
        resp = self._get(who, "/api/v1/knowledgeBase/knowledge-hub/nodes",
                         {"flattened": "true", "connectorIds": self.connector_id, "limit": 200})
        if resp.status_code in NO_ACCESS_STATUSES:
            return set()
        assert resp.status_code == 200, f"knowledge hub as {who}: HTTP {resp.status_code} {resp.text[:300]}"
        return {i["id"] for i in resp.json().get("items") or [] if i.get("nodeType") in ("record", "folder")}

    async def differences(self, want: set[str], allowed: Callable[[dict[str, Any]], bool],
                          norm: Callable[[str], str]) -> list[tuple[str, ...]]:
        records = await self.records(norm)
        have: dict[str, int] = {}
        for r in records:
            have[r["ext"]] = have.get(r["ext"], 0) + 1
        problems = [("MISSING", ext) for ext in want - set(have)]
        problems += [("DUPLICATE", ext) for ext, n in have.items() if n > 1]
        outside = {r["id"] for r in records if r["ext"] not in want and not allowed(r)}
        gate = asyncio.Semaphore(8)

        async def opens(who: str, r: dict[str, Any]) -> tuple[str, dict[str, Any], int]:
            async with gate:
                return who, r, await asyncio.to_thread(self.open_status, who, r["id"])

        mine = 0
        mine_listed = self.listed(CREATOR)
        readable_outside: set[str] = set()
        for who, r, status in await asyncio.gather(*(opens(w, r) for r in records for w in [CREATOR, *self.others])):
            if who == CREATOR:
                mine += status == 200
                if r["id"] in outside:
                    if status == 200 or r["id"] in mine_listed:
                        readable_outside.add(r["id"])
                elif status != 200:
                    problems.append(("DENIED", r["ext"], str(r["name"]), str(status)))
            elif status == 200:
                problems.append(("LEAK", who, str(r["name"])))
            elif status not in NO_ACCESS_STATUSES:
                problems.append(("UNSETTLED", who, str(r["name"]), str(status)))
        # STALE: an item outside the source's set the creator can still reach. UNLINKED: stored, but nobody reaches it.
        problems += [("STALE" if r["id"] in readable_outside else "UNLINKED", r["ext"], str(r["name"]))
                     for r in records if r["id"] in outside]
        others_listed = 0
        for who in self.others:
            seen = self.listed(who)
            others_listed += len(seen)
            problems += [("LEAK", who, f"knowledge hub lists {len(seen)}")] if seen else []
        if records and not mine_listed:
            problems.append(("DENIED", "knowledge hub lists nothing for the creator"))
        self.report = (f"source {len(want)}, records {len(records)}, creator opens {mine}, "
                       f"{len(self.others)} others open or list {others_listed + sum(p[0] == 'LEAK' for p in problems)}")
        return problems

    async def assert_owner_only(self, label: str, want: set[str], *,
                                allowed: Callable[[dict[str, Any]], bool] = lambda _r: False,
                                norm: Callable[[str], str] = str, unlinked_ok: bool = False) -> None:
        """The records are exactly the source's items (``allowed`` ones may be there too), the creator opens all of
        them and nobody else sees any. ``unlinked_ok``: after a filter change a connector may keep an excluded item's record,
        provided nobody can reach it."""
        assert want, f"{label}: the source holds nothing, so the check would prove nothing"
        assert len(self.others) >= MIN_OTHERS, f"only {len(self.others)} others probed"
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            problems = await self.differences(want, allowed, norm)
            unlinked = sum(p[0] == "UNLINKED" for p in problems)
            if unlinked_ok:
                problems = [p for p in problems if p[0] != "UNLINKED"]
            # A leak is never waited out.
            if not problems or any(p[0] == "LEAK" for p in problems) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(10)
        logger.info("%s: %s, unlinked records kept %d", label, self.report, unlinked)
        assert not problems, f"{label}: {len(problems)} difference(s): {problems[:20]} ({self.report})"

    def assert_hidden(self, record_id: str) -> bytes:
        """The creator streams a record's content; an ordinary other user can neither stream it nor see the
        connector. Returns the content."""
        other = next(who for who, user in self.others.items() if user is not None)
        mine = self.content(CREATOR, record_id)
        assert mine.status_code == 200, f"the creator streaming: HTTP {mine.status_code} {mine.text[:200]}"
        for who in (other, ADMIN):
            theirs = self.content(who, record_id)
            assert theirs.status_code in NO_ACCESS_STATUSES, f"{who} streams the record: HTTP {theirs.status_code}"
        resp = self._get(other, f"/api/v1/connectors/{self.connector_id}")
        assert resp.status_code in NO_ACCESS_STATUSES, f"{other} reads the connector: HTTP {resp.status_code}"
        return mine.content

    async def assert_manual_indexing(self, norm: Callable[[str], str] = str, *, record_type: str | None = None) -> None:
        """Every record waits; the creator indexes one on demand and only that one leaves the waiting state; nobody
        else may ask for it."""
        records = await self.records(norm)
        assert records and {r["indexing"] for r in records} == {NOT_INDEXED}, (
            f"with manual indexing every record waits: {sorted({str(r['indexing']) for r in records})}")
        target = next(r for r in records if record_type is None or r["type"] == record_type)
        path = self.client._reindex_record_path(target["id"])
        other = next(u for u in self.others.values() if u is not None)
        refused = requests.post(f"{other.base_url}{path}", headers=other.headers, json={}, timeout=120)
        assert refused.status_code in (400, *NO_ACCESS_STATUSES), (
            f"another user asked to index the creator's record: HTTP {refused.status_code} {refused.text[:200]}")
        resp = requests.post(f"{self.creator.base_url}{path}", headers=self.client._headers(), json={}, timeout=120)
        assert resp.status_code < 300, f"indexing on demand: HTTP {resp.status_code} {resp.text[:300]}"
        deadline = time.monotonic() + INDEX_WAIT_SEC
        while True:
            now = {r["id"]: r["indexing"] for r in await self.records(norm)}
            if now[target["id"]] != NOT_INDEXED:
                break
            assert time.monotonic() < deadline, "indexing on demand never started"
            await asyncio.sleep(5)
        waiting = [i for i, status in now.items() if i != target["id"] and status != NOT_INDEXED]
        assert not waiting, f"indexing one record on demand indexed {len(waiting)} others"
        logger.info("manual indexing: %d records waiting, 1 indexed on demand -> %s", len(now) - 1, now[target["id"]])


@pytest_asyncio.fixture(loop_scope="session")
async def personal(pipeshub_client: PipeshubClient, graph_provider: Any) -> AsyncGenerator[PersonalConnector, None]:
    pipeshub_client._ensure_access_token()
    connector = PersonalConnector(pipeshub_client, graph_provider)
    try:
        yield connector
    finally:
        connector.remove()
