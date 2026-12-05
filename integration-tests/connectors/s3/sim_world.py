# pyright: ignore-file

"""Amazon S3 against the connectors-simulator: buckets the test owns, and who may open what.

The simulator answers S3's REST API and STS. The S3 connector has no endpoint setting, but botocore reads
``AWS_ENDPOINT_URL_S3`` and ``AWS_ENDPOINT_URL_STS`` when the connector makes its clients, so the stack sets both to
the simulator (deployment/docker-compose/integration/docker-compose.integration.s3-sim.yml). This process drives the
simulator on its published port (``S3_SIM_URL``): its control API (``/_sim/...``) and its S3 API, signed with the
simulator's own fake keys.

Every test works in the simulator's second AWS account (``aws_partner``), in buckets named ``its3-<run>-<name>``, and
syncs with an access key it creates for itself whose policy reads only those buckets. So a test never touches what
other connectors of a shared simulator read, and it removes its buckets and its key afterwards.

After a sync the simulator's oracle (``/_sim/s3/expected`` for that key) says what a complete sync holds: every
current object of every bucket the key may list, and the folders their keys imply. The connector writes no
per-object permissions: who may open its records is who may use the connector. On a stack that manages that
(``GET /api/v1/connectors/<id>/access`` answers), a new connector is open to its creator only until it is shared with
people, teams or everyone; elsewhere a team connector is open to every member of the org. Every probed person opens
every record (``GET /api/v1/knowledgeBase/record/:id``) and must get exactly that. The differences:

  LEAK          a person opens a record they were not given the connector for
  DENIED        a person given the connector cannot open one of its records
  MISSING       an object (or a folder its key implies) inside the sync's scope has no live record
  STALE         a live record of an object (or folder) that is gone, or of a bucket the key may no longer list
  OUT_OF_SCOPE  a live record of an object the sync filters leave out
  EXTRA         a live record that names no object or folder the source has had
  DUPLICATE     two live records for one object
  UNSETTLED     opening a record answered neither 200 nor a refusal (a 5xx after retries)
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

import boto3
import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from botocore.config import Config
from botocore.exceptions import ClientError
from helper.kb_sharing import create_team, delete_team
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, log_in, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable, Iterator

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("s3-sim")

CONNECTOR_TYPE = "S3"
SIM_URL_ENV = "S3_SIM_URL"
ACCOUNT = "aws_partner"
SYNC_TIMEOUT_SEC = int(os.getenv("S3_SIM_SYNC_TIMEOUT_SEC", "600"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("S3_SIM_SETTLE_TIMEOUT_SEC", "60"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 4
# The message of this suite's faults, by which it tells its rules from other suites' in a shared fault file.
FAULT_TAG = "s3_sim suite fault"
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
# Domain of the PipesHub accounts the suite makes; nothing is ever mailed to them.
PEOPLE_DOMAIN = "simcorp.example.com"


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, retried while the stack rate-limits it or a gateway hiccups (429, 502, 503)."""
    for attempt in range(attempts):
        try:
            return call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 15))
    return None


def list_filter(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "list", "value": values}


def multiselect(values: list[str], operator: str = "in") -> dict[str, Any]:
    return {"operator": operator, "type": "multiselect", "value": values}


def date_filter(after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}


def folders_of(key: str) -> list[str]:
    """The folder paths a key implies, as the oracle counts them: every proper prefix, empty segments skipped."""
    parts = [p for p in key.rstrip("/").split("/") if p]
    return ["/".join(parts[:i]) for i in range(1, len(parts))] + (["/".join(parts)] if key.endswith("/") and parts else [])


def base_layout() -> dict[str, list[str]]:
    """Three buckets of nested prefixes: what most tests start from."""
    return {
        "docs": ["readme.md", "notes.txt", "guides/setup.md", "guides/faq.txt", "reports/2025/q4.pdf",
                 "reports/2026/q1.pdf", "reports/2026/q2.pdf", "reports/2026/drafts/q3.docx"],
        "data": ["schema.json", "exports/users.csv", "exports/teams.csv", "raw/2026/01/events.json",
                 "raw/2026/02/events.json"],
        "media": ["deck.pptx", "images/logo.png", "images/banner.jpg", "video/intro.txt"],
    }


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat().replace("+00:00", "Z")


class S3Sim:
    """The simulator's control API (``/_sim/...``, never faulted) and its S3 API, as the partner account's admin."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()
        self._armed_at = ""
        self._keys: dict[str, Any] | None = None

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def keys(self) -> dict[str, Any]:
        if self._keys is None:
            self._keys = self.call("GET", "/_sim/s3/keys")
        return self._keys

    def principal(self, name: str, account: str = ACCOUNT) -> dict[str, Any]:
        account_id = self.keys()["accounts"].get(account, account)
        return next(p for p in self.keys()["principals"] if p["name"] == name and p["account"] == account_id)

    def s3(self, access_key: str, secret: str) -> Any:
        return boto3.client(
            "s3", endpoint_url=self.base_url, region_name="us-east-1",
            aws_access_key_id=access_key, aws_secret_access_key=secret,
            config=Config(s3={"addressing_style": "path"}, retries={"mode": "standard", "max_attempts": 5},
                          request_checksum_calculation="when_required",
                          response_checksum_validation="when_required"),
        )

    def admin(self) -> Any:
        p = self.principal("partner-admin")
        return self.s3(p["access_key"], p["secret"])

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        return self.call("POST", "/_sim/s3/ops", list(ops))["done"]

    def expected(self, access_key: str, *, role: str | None = None, buckets: list[str] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"detail": "true"}
        if buckets:
            params["bucket"] = buckets
        if role:
            params["role"] = role
        else:
            params["access_key"] = access_key
        return self.call("GET", "/_sim/s3/expected", **params)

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

    def faults_fired(self, path_prefix: str) -> list[dict[str, Any]]:
        """The faults served on paths under ``path_prefix`` (a bucket of this run) since the last ``set_faults``."""
        return [e for e in self.call("GET", "/_sim/faults/log") or []
                if str(e.get("path", "")).startswith(path_prefix) and str(e.get("at", "")) >= self._armed_at]


def bucket_fault(bucket: str, code: int = 503, *, query_regex: str | None = None, method: str = "GET",
                 **trigger: Any) -> dict[str, Any]:
    """A fault on one bucket's own requests (path-style ``/<bucket>`` and ``/<bucket>/<key>``), in S3's error XML."""
    rule: dict[str, Any] = {"match": {"path_regex": f"^/{bucket}(/.*)?$", "method": method},
                            "effect": {"type": "status", "code": code, "message": FAULT_TAG}}
    if query_regex:
        rule["match"]["query_regex"] = query_regex
    if trigger:
        rule["trigger"] = trigger
    return rule


class People:
    """The probed PipesHub accounts, and the teams the suite made for them."""

    def __init__(self, admin_email: str, users: dict[str, SecondUser], teams: dict[str, str]) -> None:
        self.admin_email = admin_email
        self.users = users  # label -> account
        self.teams = teams  # team label -> team id

    def labels(self) -> list[str]:
        return ["admin", *self.users]


class S3World:
    """One test's buckets, its key, its connector, and the comparison between them."""

    def __init__(self, sim: S3Sim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: People) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph_provider
        self.people = people
        self.run = uuid.uuid4().hex[:6]
        self.admin = sim.admin()
        self.made_buckets: list[str] = []
        self.key_name = f"its3-sync-{self.run}"
        self.access_key = ""
        self.secret = ""
        self.connector_id: str | None = None
        self.instance_name = ""
        self.role: str | None = None
        # Who the connector is given to, on a stack that manages it: user labels and team labels; or everyone.
        self.everyone = False
        self.granted_users: set[str] = set()
        self.granted_teams: set[str] = set()
        self.managed: bool | None = None
        self.probe = ["admin", "member-01", "member-02"]
        self.last_report: dict[str, dict[str, int]] = {}
        # Every object and folder the source has had while this test compared: a record of one that is gone is STALE.
        self.ever_known: set[str] = set()

    # ---- the source -----------------------------------------------------------------------------------

    def b(self, name: str) -> str:
        """The full name of this run's bucket ``name``."""
        return f"its3-{self.run}-{name}"

    def make_bucket(self, name: str, *, versioned: bool = False) -> str:
        bucket = self.b(name)
        self.admin.create_bucket(Bucket=bucket)
        self.made_buckets.append(bucket)
        if versioned:
            self.admin.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        return bucket

    def put(self, name: str, key: str, body: bytes | str | None = None, *, storage_class: str | None = None) -> None:
        data = body if isinstance(body, bytes) else (body if body is not None else f"{self.b(name)}/{key} {uuid.uuid4()}").encode()
        extra = {"StorageClass": storage_class} if storage_class else {}
        self.admin.put_object(Bucket=self.b(name), Key=key, Body=data, **extra)

    def load(self, layout: dict[str, Iterable[str]], *, versioned: Iterable[str] = ()) -> None:
        """Makes each bucket of ``layout`` (name -> keys) and its objects; each body names its key."""
        versioned = set(versioned)
        for name, keys in layout.items():
            self.make_bucket(name, versioned=name in versioned)
            for key in keys:
                self.put(name, key)

    def delete(self, name: str, key: str, version_id: str | None = None) -> dict[str, Any]:
        args = {"VersionId": version_id} if version_id else {}
        return self.admin.delete_object(Bucket=self.b(name), Key=key, **args)

    def rename(self, name: str, old: str, new: str, *, to: str | None = None) -> None:
        """A rename or move as S3 has it: a copy under the new key, then the old key deleted."""
        self.admin.copy_object(Bucket=self.b(to or name), Key=new, CopySource={"Bucket": self.b(name), "Key": old})
        self.delete(name, old)

    def date(self, name: str, last_modified_ms: int, *, key: str | None = None, prefix: str | None = None) -> None:
        """Dates objects in the past, as a seeded corpus or a multipart upload started earlier would be."""
        op: dict[str, Any] = {"op": "set_last_modified", "bucket": self.b(name), "account": ACCOUNT,
                              "last_modified": iso(last_modified_ms)}
        if key is not None:
            op["key"] = key
        elif prefix is not None:
            op["prefix"] = prefix
        self.sim.ops(op)

    def set_policy(self, name: str, policy: dict[str, Any] | None) -> None:
        self.sim.ops({"op": "set_bucket_policy", "bucket": self.b(name), "account": ACCOUNT, "policy": policy})

    def deny_key(self, name: str, actions: list[str], resource_suffix: str = "") -> None:
        """A bucket policy that denies this run's sync key ``actions`` on the bucket (or ``<bucket>/<suffix>``)."""
        arn = self.principal_arn()
        resource = f"arn:aws:s3:::{self.b(name)}{resource_suffix}"
        self.set_policy(name, {"Version": "2012-10-17", "Statement": [
            {"Effect": "Deny", "Principal": {"AWS": arn}, "Action": actions, "Resource": resource}]})

    def principal_arn(self) -> str:
        return f"arn:aws:iam::{self.sim.keys()['accounts'][ACCOUNT]}:user/{self.key_name}"

    def drop_bucket(self, bucket: str) -> None:
        """Empties a bucket, every version and delete marker too, and deletes it."""
        try:
            pages = self.admin.get_paginator("list_object_versions").paginate(Bucket=bucket)
            for page in pages:
                doomed = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                          for v in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
                for i in range(0, len(doomed), 1000):
                    self.admin.delete_objects(Bucket=bucket, Delete={"Objects": doomed[i:i + 1000], "Quiet": True})
            self.admin.delete_bucket(Bucket=bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchBucket":
                raise

    def make_key(self, *, status: str = "Active") -> None:
        """This run's sync key: may list every bucket of the account, and list and read only this run's buckets."""
        mine = f"arn:aws:s3:::its3-{self.run}-*"
        policy = {"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": ["s3:ListAllMyBuckets", "s3:GetBucketLocation"], "Resource": "*"},
            {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:ListBucketVersions"], "Resource": mine},
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:GetObjectVersion"], "Resource": f"{mine}/*"},
        ]}
        done = self.sim.ops({"op": "put_principal", "account": ACCOUNT, "name": self.key_name, "policy": policy,
                             "status": status})[0]
        self.access_key, self.secret = done["access_key"], done["secret"]

    def set_key_status(self, status: str) -> None:
        self.sim.ops({"op": "set_key_status", "access_key": self.access_key, "status": status})

    def tear_down_source(self) -> None:
        try:
            self.sim.clear_faults()
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        for bucket in self.made_buckets:
            try:
                self.drop_bucket(bucket)
            except Exception:
                logger.exception("Could not remove bucket %s", bucket)
        if self.access_key:
            try:
                self.sim.ops({"op": "delete_principal", "access_key": self.access_key})
            except (requests.RequestException, RuntimeError):
                logger.exception("Could not remove the sync key")

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, layout: dict[str, Iterable[str]] | None = None, *, versioned: Iterable[str] = (),
                    sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    enable: bool = True, role: str | None = None) -> str | None:
        """Makes the buckets and the key, creates a connector for them (manual indexing by default: these tests are
        about what is stored and who opens it, and an indexing run per record would only slow them) and runs its first
        sync. ``role`` syncs with that role's sessions instead (the connector's IAM role mode)."""
        if layout:
            self.load(layout, versioned=versioned)
        if not self.access_key:
            self.make_key()
        self.role = role
        if role:
            base = self.sim.principal("pipeshub-assume-base", "aws")
            role_doc = next(r for r in self.sim.keys()["roles"] if r["arn"] == role)
            auth = {"authType": "IAM_ROLE", "accessKey": base["access_key"], "secretKey": base["secret"],
                    "roleArn": role, "externalId": role_doc.get("external_id") or ""}
            auth_type = "IAM_ROLE"
        else:
            auth = {"authType": "ACCESS_KEY", "accessKey": self.access_key, "secretKey": self.secret}
            auth_type = "ACCESS_KEY"
        self.instance_name = f"S3 (it-s3) {self.run}"
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=self.instance_name, scope="team",
            config={"auth": auth}, auth_type=auth_type,
        ))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.managed = self._access_view() is not None
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        filters = {"sync": {"values": sync_filters or {}},
                   "indexing": {"values": MANUAL_INDEXING if manual_indexing else AUTO_INDEXING}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    def set_auth(self, auth: dict[str, Any]) -> None:
        """New credentials, as an admin pastes a rotated key; the connector must be off."""
        patiently(lambda: self.client.update_connector_config(self.connector_id, {"auth": auth}))

    async def enable(self) -> str | None:
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *,
                             manual_indexing: bool = True) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; returns the outcome of
        the sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, manual_indexing=manual_indexing)
        return await self.enable()

    def remove_connector(self) -> None:
        if os.getenv("S3_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s and its buckets for inspection", self.connector_id)
            return
        if self.connector_id:
            for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                           lambda: self.client.delete_connector(self.connector_id)):
                try:
                    patiently(action)
                except (PipeshubClientError, requests.RequestException):
                    logger.exception("Teardown of connector %s failed", self.connector_id)
        self.tear_down_source()

    # ---- who the connector is given to ----------------------------------------------------------------

    def _access_view(self) -> dict[str, Any] | None:
        resp = self.client.request("GET", f"/api/v1/connectors/{self.connector_id}/access")
        if resp.status_code == 429:
            time.sleep(5)
            return self._access_view()
        return resp.json() if resp.status_code == 200 else None

    def _access_call(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(8):
            resp = self.client.request(method, f"/api/v1/connectors/{self.connector_id}/access{path}", json=body)
            if resp.status_code in (429, 502, 503) and attempt < 7:
                time.sleep(min(3 * (attempt + 1), 15))
                continue
            assert resp.status_code < 300, f"{method} access{path} {body}: HTTP {resp.status_code} {resp.text[:300]}"
            return resp.json()
        return {}

    def share_with_everyone(self, enabled: bool) -> None:
        self._access_call("PUT", "/everyone", {"enabled": enabled})
        self.everyone = enabled

    def grant(self, users: Iterable[str] = (), teams: Iterable[str] = ()) -> None:
        users, teams = list(users), list(teams)
        self._access_call("POST", "/members", {"userIds": [self.people.users[u].user_id for u in users],
                                               "teamIds": [self.people.teams[t] for t in teams]})
        self.granted_users |= set(users)
        self.granted_teams |= set(teams)

    def revoke(self, users: Iterable[str] = (), teams: Iterable[str] = ()) -> None:
        users, teams = list(users), list(teams)
        self._access_call("DELETE", "/members", {"userIds": [self.people.users[u].user_id for u in users],
                                                 "teamIds": [self.people.teams[t] for t in teams]})
        self.granted_users -= set(users)
        self.granted_teams -= set(teams)

    def may_open(self, label: str) -> bool:
        """Whether a person is given the connector, so may open every one of its records."""
        if label == "admin" or not self.managed or self.everyone:
            return True
        if label in self.granted_users:
            return True
        return any(label.startswith(f"{team}-") for team in self.granted_teams)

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
        """The outcome of the run that ends after ``before`` and leaves the connector idle. The platform may chain a
        run it declined meanwhile right behind it; each run that ends gives the next one the full timeout."""
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        last = before
        while True:
            doc = self._connector()
            finished = doc.get("lastSyncFinishedAtTimestamp") or 0
            if finished > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if finished > last:
                logger.info("A run of %s ended (%s); another follows it", self.connector_id, doc.get("lastSyncOutcome"))
                last = finished
                deadline = time.monotonic() + SYNC_TIMEOUT_SEC
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any], *, queued_retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded. A run the
        platform has queued already is waited out first, so the run asked for is the one that ends last."""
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
        self.remember_source()
        return outcome

    def remember_source(self) -> None:
        """Notes every object and folder the source has now, so a record of one that later goes is told STALE."""
        try:
            self.ever_known |= self.expected_ids()[2]
        except RuntimeError:
            # The oracle answers nothing for a key that is deactivated or deleted; the next comparison notes it.
            logger.info("The oracle has no answer for the sync key now")

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: "
                "r.externalRecordId, recordName: r.recordName, isDeleted: r.isDeleted, "
                "indexingStatus: r.indexingStatus, version: r.version, externalRevisionId: r.externalRevisionId}",
                bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
                "r.recordName AS recordName, r.isDeleted AS isDeleted, r.indexingStatus AS indexingStatus, "
                "r.version AS version, r.externalRevisionId AS externalRevisionId", params)
        return [r for r in rows or [] if not r.get("isDeleted")]

    async def ids(self) -> dict[str, str]:
        """External record id (``<bucket>/<key>``) -> record id."""
        return {r["externalRecordId"]: r["id"] for r in await self.records()}

    async def record_of(self, name: str, key: str) -> dict[str, Any] | None:
        ext = f"{self.b(name)}/{key.lstrip('/')}"
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    def stream(self, record_id: str) -> requests.Response:
        """The record's content as the admin streams it; any status comes back (a refusal is an answer here)."""
        for attempt in range(6):
            self.client._ensure_access_token()
            resp = requests.get(f"{self.client.base_url}{self.client._stream_record_path(record_id)}",
                                headers=self.client._headers(), timeout=120)
            if resp.status_code not in (429, 502, 503):
                return resp
            time.sleep(min(2 ** attempt, 15))
        return resp

    # ---- the comparison --------------------------------------------------------------------------------

    def oracle(self) -> dict[str, Any]:
        # A role's ListBuckets names its own account's buckets only; this run's are named, as its filter names them.
        return self.sim.expected(self.access_key, role=self.role,
                                 buckets=[b for b in self.made_buckets] if self.role else None)

    def expected_ids(self, in_scope: Callable[[str, str], bool] | None = None,
                     oracle: dict[str, Any] | None = None) -> tuple[set[str], set[str], set[str]]:
        """What a complete sync holds, as external record ids: (files, folders, every name the source has at all).
        ``in_scope(bucket, key)`` is the sync filters' rule for a file; folders are the ones in-scope files imply.
        Only this run's buckets count: the account's other buckets are listed but not readable by the key."""
        files: set[str] = set()
        folders: set[str] = set()
        known: set[str] = set()
        for bucket in (oracle or self.oracle())["buckets"]:
            name = bucket["name"]
            if not name.startswith(f"its3-{self.run}-"):
                continue
            for key in bucket.get("keys") or []:
                known.add(f"{name}/{key.lstrip('/')}")
                known.update(f"{name}/{f}" for f in folders_of(key))
            if not bucket.get("listable"):
                continue
            for key in bucket.get("keys") or []:
                if in_scope and not in_scope(name, key):
                    continue
                if not key.endswith("/"):
                    files.add(f"{name}/{key.lstrip('/')}")
                # A folder marker ("a/b/", the console's "Create folder") is the folder a/b and implies a.
                folders.update(f"{name}/{f}" for f in folders_of(key))
        return files, folders, known

    def _headers_for(self, label: str) -> tuple[str, dict[str, str]]:
        if label == "admin":
            self.client._ensure_access_token()
            return self.client.base_url, self.client._headers()
        user = self.people.users[label]
        return user.base_url, user.headers

    def _open(self, label: str, record_id: str) -> int:
        """The status of opening a record as a person; a rate limit is waited out and an expired login renewed."""
        status = 0
        for attempt in range(8):
            base, headers = self._headers_for(label)
            resp = requests.get(f"{base}/api/v1/knowledgeBase/record/{record_id}", headers=headers, timeout=60)
            status = resp.status_code
            if status == 401 and label != "admin":
                user = self.people.users[label]
                user.token = log_in(user.base_url, user.email, user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: Iterable[dict[str, Any]], labels: list[str]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(label: str, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (label, record_id), await asyncio.to_thread(self._open, label, record_id)

        return dict(await asyncio.gather(*(one(label, r["id"]) for r in records for label in labels)))

    async def differences(self, in_scope: Callable[[str, str], bool] | None = None, *,
                          probe: list[str] | None = None, open_records: bool = True) -> list[dict[str, Any]]:
        """Every way PipesHub differs from the source for the probed people (``probe``: labels, default
        ``self.probe``). With ``open_records`` off only the graph is compared (for listings too big to open)."""
        labels = probe or self.probe
        oracle = self.oracle()
        listable = {b["name"] for b in oracle["buckets"] if b.get("listable")}
        files, folders, known = self.expected_ids(in_scope, oracle)
        self.ever_known |= known
        wanted = files | folders
        records = await self.records()
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        problems: list[dict[str, Any]] = []
        for ext in sorted(wanted - set(by_external)):
            problems.append({"type": "MISSING", "id": ext, "kind": "folder" if ext in folders else "file"})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "id": ext, "records": len(recs)})
            if ext in wanted:
                continue
            if ext.endswith("/") and ext.rstrip("/") in wanted:
                # A folder marker stored under its key, beside the folder's own record.
                problems.append({"type": "DUPLICATE", "id": ext, "of": ext.rstrip("/")})
                continue
            if ext in known:
                kind = "OUT_OF_SCOPE" if ext.split("/", 1)[0] in listable else "STALE"
            else:
                kind = "STALE" if ext in self.ever_known else "EXTRA"
            problems.append({"type": kind, "id": ext})
        report: dict[str, Counter] = {label: Counter(pipeshub=0) for label in labels}
        if open_records:
            opened = await self._who_opens(records, labels)
            for record in records:
                for label in labels:
                    status = opened[(label, record["id"])]
                    if status != 200 and status not in NO_ACCESS_STATUSES:
                        problems.append({"type": "UNSETTLED", "user": label, "id": record["externalRecordId"],
                                         "status": status})
                        continue
                    report[label]["pipeshub"] += status == 200
                    if status == 200 and not self.may_open(label):
                        problems.append({"type": "LEAK", "user": label, "id": record["externalRecordId"]})
                    elif status != 200 and self.may_open(label) and record["externalRecordId"] in wanted:
                        problems.append({"type": "DENIED", "user": label, "id": record["externalRecordId"],
                                         "status": status})
        for label in labels:
            report[label]["oracle"] = len(wanted) if self.may_open(label) else 0
        self.last_report = {label: dict(c) for label, c in report.items()}
        return problems

    async def assert_matches_source(self, label: str, in_scope: Callable[[str, str], bool] | None = None, *,
                                    allow: Callable[[dict[str, Any]], bool] | None = None,
                                    probe: list[str] | None = None,
                                    open_records: bool = True) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records they should, and nothing is missing, stale or stored twice.
        ``allow(problem)`` names known differences a test asserts on its own; they are returned."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found = await self.differences(in_scope, probe=probe, open_records=open_records)
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / expected): %s", label, self.last_report)
        assert not problems, (
            f"{label}: PipesHub differs from S3 in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}"
        )
        return [p for p in found if allow and allow(p)]


# ---- fixtures --------------------------------------------------------------------------------------------

# label -> what the access tests give that person: the connector itself, a team that is given it, a team that is
# not, or nothing.
PEOPLE = (
    *(f"member-{i:02d}" for i in range(1, 9)),
    "granted-1", "granted-2",
    "team-a-1", "team-a-2", "team-a-3",
    "team-b-1",
)
TEAMS = ("team-a", "team-b")


@pytest.fixture(scope="session")
def s3_sim() -> S3Sim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The S3 simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = S3Sim(url)
    try:
        sim.call("GET", "/_sim/health")
        sim.keys()
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


@pytest.fixture(scope="session")
def s3_sim_people(s3_sim: S3Sim, pipeshub_client: PipeshubClient) -> Iterator[People]:
    """Fourteen PipesHub accounts besides the admin, and two teams (``team-a``: three of them, ``team-b``: one). Kept
    after the session, as the other simulator suites keep theirs: a deleted email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    users = {label: source_user_account(pipeshub_client, f"s3it-{label}@{PEOPLE_DOMAIN}", f"S3 IT {label}")
             for label in PEOPLE}
    teams = {team: create_team(pipeshub_client, [u.user_id for label, u in users.items() if label.startswith(f"{team}-")])
             for team in TEAMS}
    people = People(os.getenv("PIPESHUB_TEST_USER_EMAIL", "admin"), users, teams)
    yield people
    for team_id in teams.values():
        delete_team(pipeshub_client, team_id, strict=False)


@pytest_asyncio.fixture(loop_scope="session")
async def s3_world(
    s3_sim: S3Sim,
    s3_sim_people: People,
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[S3World, None]:
    world = S3World(s3_sim, pipeshub_client, graph_provider, s3_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
