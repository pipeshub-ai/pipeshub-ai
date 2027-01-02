"""One PipesHub org wired to one simulated GitHub.

Real: the GitHub Teams connector and every helper module, its async data source and
httpx client (over a real socket to the simulator), DataSourceEntitiesProcessor,
GraphDataStore, SyncPoint and the graph database (Neo4j or ArangoDB). Simulated:
GitHub (``sim``), the message broker (events are captured) and the config store.

``World.sync(full=True)`` repeats what ``EventService`` does before a full sync (delete
the connector's sync points and sync edges), then calls ``run_sync``. A filter change
makes the next sync a full one, as ``pendingFullSync`` does in the product.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import shutil
import ssl
import tempfile
import types
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.content_cache.content_fetch import GitRemote
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync import sync_runner
from app.connectors.sources.github_teams import runtime as runtime_module
from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
from app.connectors.sources.github_teams.git_sync import GitSync
from app.core.org_context import OrgContext, bind
from app.modules.transformers.blob_storage import BlobStorage
from app.sources.client.github import github as client_module
from app.sources.external.github import github_async as ds_module
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.github_teams.sim import spec as gh_spec
from tests.integration.github_teams.sim.gitmirror import GitMirror
from tests.integration.github_teams.sim.model import (
    Behaviour,
    Issue,
    PullRequest,
    Repo,
    User,
)
from tests.integration.github_teams.sim.model import World as GitHub
from tests.integration.github_teams.sim.rest import ApiServer, Internet
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support.git_host import GitHttpHost, https_pki
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from app.models.entities import Record

ARANGO_DB = "github_teams_it"

# Fields GitHub really leaves out of some payloads, so the connector's ``getattr(x, f,
# None)`` on them is a real code path rather than a simulator gap. Every other read of a
# field the simulator did not put in the payload fails the test.
ABSENT_ON_PURPOSE: dict[str, tuple[str, Any]] = {
    # field: (why GitHub leaves it out, which payloads it may be missing from)
    "email": ("simple-user (member/collaborator listings) has no email field", None),
    "name": ("simple-user has no name field", None),
    "previous_filename": ("diff-entry carries it only for renamed files", None),
    "patch": ("diff-entry omits it for binary or very large diffs", None),
    "size": ("git tree entries for folders have no size", lambda d: d.get("type") == "tree"),
    "in_reply_to_id": ("review comments carry it only on replies", lambda d: "pull_request_review_id" in d),
    "created_at": ("pull-request-review has submitted_at only", lambda d: "submitted_at" in d),
    "updated_at": ("pull-request-review has submitted_at only", lambda d: "submitted_at" in d),
}

class OrgBound:
    """The PostgreSQL graph provider checks the org of every call (``org_context_missing`` otherwise): this binds the world's
    org around each coroutine call, as a request or a job would. Plain attributes and sync methods pass through."""

    def __init__(self, provider: Any, org_id: str, db: Any) -> None:  # noqa: ANN401
        self._p, self._org, self._db = provider, org_id, db

    async def disconnect(self) -> None:
        await self._db.close()

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        attr = getattr(self._p, name)
        if not inspect.iscoroutinefunction(attr):
            return attr

        async def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            with bind(OrgContext(self._org, None, "job", "job:github-teams-it", "t")):
                return await attr(*args, **kwargs)

        return call


async def connect_postgres(monkeypatch: Any) -> tuple[Any, Any]:  # noqa: ANN401
    """The production PostgreSQL graph provider on the migrated test database (PG_CORE_URL, see
    ``scripts/prepare_pg_test_db.sh``)."""
    from app.core.db import DbConfig, KernelDB
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    if not os.environ.get("PG_CORE_URL"):
        pytest.skip("PG_CORE_URL is not set")
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")  # as the provider's own real-database suites: payloads are the connector's
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    return PostgresGraphProvider(logging.getLogger("github_teams_it.postgres"), db), db


async def connect(backend: str, monkeypatch: Any) -> Any:  # noqa: ANN401
    """The production graph provider on the integration graph store (NEO4J_IT_URI /
    ARANGO_IT_URL, see ``tests.integration.real_graph``)."""
    logger = logging.getLogger(f"github_teams_it.{backend}")
    if backend == "postgres":
        return await connect_postgres(monkeypatch)
    try:
        if backend == "neo4j":
            return await connect_neo4j(logger, monkeypatch)
        return await connect_arango(logger, ARANGO_DB)
    except Exception as exc:
        backend_unavailable(backend, exc)


# Every node this suite writes carries its org or its connector; nothing else is touched.
_OWNED_BY = ("orgId", "connectorId")


async def remove_owned(graph: Any, org_id: str, connector_id: str) -> None:  # noqa: ANN401
    """Delete what one World wrote, and only that: the database is shared with every
    other real-graph suite."""
    with contextlib.suppress(Exception):
        await graph.delete_connector_instance(connector_id, org_id)
    for collection in CollectionNames:
        keys: set[str] = set()
        for prop, value in zip(_OWNED_BY, (org_id, connector_id)):
            try:
                docs = await graph.get_nodes_by_filters(collection.value, {prop: value}) or []
            except Exception:
                continue
            keys.update(str(d.get("_key") or d.get("id")) for d in docs if d.get("_key") or d.get("id"))
        if keys:
            await graph.delete_nodes_and_edges(sorted(keys), collection.value)
    for key, collection in ((connector_id, CollectionNames.APPS), (org_id, CollectionNames.ORGS)):
        await graph.delete_nodes_and_edges([key], collection.value)


class Producer:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []  # not yet consumed by ``World.index``
        self.history: list[tuple[str, dict[str, Any]]] = []  # everything ever sent

    async def initialize(self) -> None:
        return None

    async def send_message(self, topic: str, message: dict[str, Any], key: str | None = None, **_: Any) -> bool:  # noqa: ANN401
        self.events.append((topic, message))
        self.history.append((topic, message))
        return True

    async def send_messages(self, topic: str, items: list[Any], **_: Any) -> list[bool]:  # noqa: ANN401
        for _key, message in items:
            self.events.append((topic, message))
            self.history.append((topic, message))
        return [True] * len(items)

    def of_type(self, event_type: str) -> list[dict[str, Any]]:
        return [m for _, m in self.events if isinstance(m, dict) and m.get("eventType") == event_type]


class ConfigService(InMemoryConfigService):
    """The shared in-memory store (every key the processor writes, such as the source-account state, is kept), with the connector's
    config and the platform settings this world sets."""

    def __init__(self, connector_id: str, config: dict[str, Any]) -> None:
        super().__init__()
        self.connector_id = connector_id
        self.config = config
        self.platform: dict[str, Any] = {}
        self.fail_reads = 0  # the next N reads of the connector config raise

    async def get_config(self, path: str, default: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
        if path == f"/services/connectors/{self.connector_id}/config":
            if self.fail_reads:
                self.fail_reads -= 1
                raise ConnectionError("config store unavailable")
            return json.loads(json.dumps(self.config))
        if path == "/services/platform/settings":
            return self.platform or default
        return await super().get_config(path, default, **kwargs)

    async def compare_and_set_config(self, key, expected, new) -> bool:
        # The connector processor keeps its per-connector account state by compare-and-set (SourceAccounts).
        if await self.get_config(key) != expected:
            return False
        return await self.set_config(key, new)


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self, level: int = logging.WARNING) -> list[str]:
        return [r.getMessage() for r in self.records if r.levelno >= level]

    def text(self) -> str:
        out = []
        for r in self.records:
            out.append(r.getMessage())
            if r.exc_info and r.exc_info[1] is not None:
                out.append(repr(r.exc_info[1]))
        return "\n".join(out)


@dataclass
class Diff:
    over: list[tuple[str, str]] = field(default_factory=list)   # PipesHub shows, GitHub would not
    under: list[tuple[str, str]] = field(default_factory=list)  # GitHub shows, PipesHub does not
    stale: list[str] = field(default_factory=list)              # indexed, gone from GitHub or scope
    missing: list[str] = field(default_factory=list)            # in scope on GitHub, not indexed

    def clean(self) -> bool:
        return not (self.over or self.under or self.stale or self.missing)

    def __str__(self) -> str:
        return (f"over-granted={sorted(self.over)} under-granted={sorted(self.under)} "
                f"stale={sorted(self.stale)} missing={sorted(self.missing)}")


class World:
    def __init__(self, backend: str, graph: Any, gh: GitHub) -> None:  # noqa: ANN401
        if backend == "postgres":
            graph, self._pg_db = graph  # (provider, db); wrapped below once the org id exists
        self.backend, self.graph, self.gh = backend, graph, gh
        self.api = ApiServer(gh)
        self.internet = Internet(gh, self.api)
        suffix = uuid.uuid4().hex[:10]
        # The PostgreSQL graph store holds an org id to its own format (24 hex characters); the others take any text.
        self.org_id = uuid.uuid4().hex[:24] if backend == "postgres" else f"org-gh-{suffix}"
        self.connector_id = f"ghteams-{suffix}"
        self.creator_id = f"user-creator-{suffix}"
        if backend == "postgres":
            self.graph = graph = OrgBound(graph, self.org_id, self._pg_db)
        self.creator_email = "admin@acme.com"
        # A sync that showed the creator's account records them in the listed-authenticators marker for good.
        self.creator_was_listed = False
        self.logger = logging.getLogger(f"github_teams_it.world.{suffix}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logs = LogCapture()
        self.logger.addHandler(self.logs)
        self.producer = Producer()
        self.store = GraphDataStore(self.logger, graph)
        self.processor = DataSourceEntitiesProcessor(self.logger, self.store, InMemoryConfigService())
        self.processor.org_id = self.org_id
        self.processor.messaging_producer = self.producer
        self.users: dict[str, str] = {}  # email -> PipesHub userId
        self.config: dict[str, Any] = {}
        self.config_service: ConfigService | None = None
        self.connector: GitHubTeamsConnector | None = None
        self.sleeps: list[float] = []
        self.scope: set[int] = set()  # repo ids the sync filter selects
        self.branch: str | None = None  # the Branch sync filter; None = each repo's default
        self.synced_once = False
        self.pending_full_sync = False
        self.absent_reads: list[str] = []
        self.index_failures: list[tuple[str, str]] = []
        # Virtual record id -> the stored text of an issue or a pull request, as the blob storage hands it out.
        self.stored: dict[str, dict[str, Any]] = {}
        self.http_timeout = 30.0
        self.soft_delete = False

    # ------------------------------------------------------------------ setup

    @classmethod
    async def create(cls, backend: str, monkeypatch: Any, *, behaviour: Behaviour | None = None,  # noqa: ANN401
                     soft_delete: bool = False, git_mode: bool = False) -> "World":
        graph = await connect(backend, monkeypatch)
        world = cls(backend, graph, GitHub(behaviour))
        try:
            graph = world.graph
            world.soft_delete = soft_delete
            if git_mode:
                await world._start_git_host(monkeypatch)
            await world.api.start()
            world._patch(monkeypatch)
            now = get_epoch_timestamp_in_ms()
            await graph.batch_upsert_nodes(
                [{"id": world.org_id, "name": "Acme", "accountType": "enterprise", "isActive": True,
                  "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
            await graph.batch_upsert_nodes(
                [{"id": world.connector_id, "name": "GitHub Teams", "type": Connectors.GITHUB_TEAMS.value,
                  "appGroup": "Github", "scope": "team", "isActive": True, "createdBy": world.creator_id,
                  "authType": "API_TOKEN", "isConfigured": True, "isAuthenticated": True, "orgId": world.org_id,
                  "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)
            await world.add_pipeshub_user(world.creator_email, user_id=world.creator_id)
        except BaseException:
            # The graph connection (a PostgreSQL pool) is open: a fixture whose setup raised never reaches ``destroy``, so it is closed here.
            with contextlib.suppress(Exception):
                await world.destroy()
            raise
        return world

    async def _start_git_host(self, monkeypatch: Any) -> None:  # noqa: ANN401
        """Serve the simulator's repositories over smart HTTP (TLS, loopback) and make the connector's git mode read them: every
        commit the simulator makes is also a real commit, and the connector's ``GitSync`` is pointed at this host."""
        self.git_root = Path(tempfile.mkdtemp(prefix="s8a-sim-", dir=os.environ.get("TMPDIR") or None))
        self.gh.git_mirror = GitMirror(self.git_root / "srv")
        ca, cert, key = https_pki(["localhost"])
        for name, text in (("ca", ca), ("cert", cert), ("key", key)):
            (self.git_root / f"{name}.pem").write_text(text)
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(str(self.git_root / "cert.pem"), str(self.git_root / "key.pem"))
        self.git_host = GitHttpHost(self.git_root / "srv")
        await self.git_host.start("127.0.0.1", tls=tls)

    def _use_git_mode(self, connector: GitHubTeamsConnector) -> None:
        repos = connector.repos
        root = self.git_root
        repos.git = GitSync(
            repos, cache_root=root / "cache", scratch_root=root / "scratch", ca_file=str(root / "ca.pem"),
            remote_for=lambda r: GitRemote(f"https://localhost:{self.git_host.port}/{r.full_name}.git", self.gh.sync_token.value),
            environ={"GITHUB_FULL_SYNC_CONTENT_SOURCE": "git"},
        )

    def _patch(self, monkeypatch: Any) -> None:  # noqa: ANN401
        world, gh = self, self.gh

        def _async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:  # noqa: ANN401
            kwargs["transport"] = world.internet
            kwargs["timeout"] = min(float(kwargs.get("timeout") or 30.0), world.http_timeout)
            return httpx.AsyncClient(*args, **kwargs)

        shim = types.SimpleNamespace(**{n: getattr(httpx, n) for n in dir(httpx) if not n.startswith("__")})
        shim.AsyncClient = _async_client
        monkeypatch.setattr(ds_module, "httpx", shim)

        # GitHub's clock is the simulator's: reset epochs and Retry-After are judged by it.
        clock = types.SimpleNamespace(time=lambda: gh.clock.t, monotonic=lambda: gh.clock.t)
        monkeypatch.setattr(ds_module, "time", clock)
        monkeypatch.setattr(client_module, "time", clock)
        monkeypatch.setattr(runtime_module, "time", clock)

        async def _sleep(delay: float, *_: Any, **__: Any) -> None:  # noqa: ANN401
            world.sleeps.append(delay)
            gh.clock.advance(delay)

        aio = types.SimpleNamespace(**{n: getattr(asyncio, n) for n in dir(asyncio) if not n.startswith("__")})
        aio.sleep = _sleep
        monkeypatch.setattr(runtime_module, "asyncio", aio)

        original = ds_module.GhObject.__getattr__

        def audited(obj: Any, name: str) -> Any:  # noqa: ANN401
            try:
                value = original(obj, name)
            except AttributeError:
                allowed = ABSENT_ON_PURPOSE.get(name)
                if not name.startswith("_") and not (allowed and (allowed[1] is None or allowed[1](obj._data))):
                    gh.gaps.append(f"connector read field {name!r}, which the simulator did not put in "
                                   f"the payload (keys: {sorted(obj._data)[:12]}...)")
                world.absent_reads.append(name)
                raise
            if value == gh_spec.FILLER_STR or value == gh_spec.FILLER_INT or (
                    isinstance(value, str) and gh_spec.FILLER_STR in value):
                gh.gaps.append(f"connector read field {name!r}, which the simulator does not model")
            return value

        monkeypatch.setattr(ds_module.GhObject, "__getattr__", audited)

        # The download alone: where a text is stored, the product looks up in the graph.
        async def _download(_: BlobStorage, virtual_record_id: str, org_id: str, lookup_result: dict[str, Any] | None = None,
                            *, relookup: bool = True, head_only: bool = False, sizing: dict | None = None) -> dict[str, Any] | None:
            assert org_id == world.org_id and lookup_result == {"record_doc_id": f"doc-{virtual_record_id}", "fileSizeBytes": 10}
            return world.stored[virtual_record_id]

        monkeypatch.setattr(BlobStorage, "_download_record", _download)

    async def add_pipeshub_user(self, email: str, *, user_id: str | None = None, active: bool = True) -> str:
        user_id = user_id or f"user-{uuid.uuid4().hex[:10]}"
        key = f"ukey-{uuid.uuid4().hex[:12]}"
        now = get_epoch_timestamp_in_ms()
        await self.graph.batch_upsert_nodes(
            [{"id": key, "userId": user_id, "orgId": self.org_id, "email": email, "fullName": email,
              "isActive": active, "createdAtTimestamp": now, "updatedAtTimestamp": now}],
            collection=CollectionNames.USERS.value)
        await self.graph.batch_create_edges(
            [{"from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.org_id,
              "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.BELONGS_TO.value)
        # As the product's user-added flow does: every org user is in the org's "All" team.
        await self.graph.add_user_to_all_team(self.org_id, key)
        self.users[email] = user_id
        return user_id

    def configure(self, repos: list[Repo], *, indexing: dict[str, bool] | None = None,
                  repo_names: list[str] | None = None) -> None:
        token = self.gh.sync_token
        assert token is not None, "call gh.set_sync_account first"
        names = repo_names if repo_names is not None else [r.full_name for r in repos]
        if self.synced_once:
            self.pending_full_sync = True
        self.scope = {r.id for r in repos}
        self.branch = None
        self.config.clear()
        self.config.update({
            "auth": {"authType": "API_TOKEN", "token": token.value}, "credentials": {},
            "filters": {
                "sync": {"values": {"repo_ids": {"operator": "in", "type": "select", "value": names}} if names else {}},
                "indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": v}
                                        for k, v in (indexing or {}).items()}},
            }})

    def configure_orgs(self, orgs: list[str]) -> None:
        """A legacy configuration that selects whole organizations (no repository)."""
        self.configure([], repo_names=[])
        self.config["filters"]["sync"]["values"] = {
            "org_ids": {"operator": "in", "type": "multiselect", "value": orgs}}
        self.scope = {r.id for r in self.gh.repos.values() if r.owner.login in orgs and not r.deleted}

    def select(self, repos: list[Repo]) -> None:
        """The admin picks a different repository: the next sync is a full one. The form
        clears the branch with it, as a branch of the old repository means nothing here."""
        self.config["filters"]["sync"]["values"] = {
            "repo_ids": {"operator": "in", "type": "select", "value": [r.full_name for r in repos]}}
        self.scope = {r.id for r in repos}
        self.branch = None
        if self.synced_once:
            self.pending_full_sync = True

    def save_repos(self, repos: list[Repo]) -> bool:
        """The admin edits the repository list of an instance that syncs several. Whether the next sync is a full one is
        decided by the product's own rule (``code_filters_need_full_sync``), not by this harness."""
        import copy

        from app.connectors.core.registry.code_indexing_flags import (
            code_filters_need_full_sync,
        )

        old = copy.deepcopy(self.config)
        self.config["filters"]["sync"].setdefault("values", {})["repo_ids"] = {
            "operator": "in", "type": "multiselect", "value": [r.full_name for r in repos]}
        self.scope = {r.id for r in repos}
        needs = code_filters_need_full_sync(old, self.config)
        if needs and self.synced_once:
            self.pending_full_sync = True
        return needs

    def set_window(self, start_seconds: int) -> None:
        """The admin sets the "updated since" window (GitHub time): a filter change."""
        self.config["filters"]["sync"]["values"]["modified"] = {
            "operator": "is_after", "type": "datetime", "value": {"start": start_seconds * 1000, "end": None}}
        if self.synced_once:
            self.pending_full_sync = True

    def set_branch(self, branch: str | None) -> None:
        """The admin picks the branch to sync (None clears it). Unlike other filter
        changes it asks for no full sync (``sync_filters_changed_beyond_branch``): the
        next sync sees the checkpoint's branch differ and syncs the difference."""
        values = self.config["filters"]["sync"]["values"]
        if branch is None:
            values.pop("branch", None)
        else:
            values["branch"] = {"operator": "in", "type": "select", "value": [branch]}
        self.branch = branch

    def save_sync_filter(self, key: str, entries: list[str] | None) -> bool:
        """The admin saves a list filter (Exclude, Include, Pinned revisions). Whether the next sync is a full one is decided by
        the product's own rule (``code_filters_need_full_sync``, the one every save route uses), not by this harness."""
        import copy

        from app.connectors.core.registry.code_indexing_flags import (
            code_filters_need_full_sync,
        )

        old = copy.deepcopy(self.config)
        values = self.config["filters"]["sync"].setdefault("values", {})
        if entries is None:
            values.pop(key, None)
        else:
            values[key] = {"operator": "in", "type": "list", "value": list(entries)}
        needs = code_filters_need_full_sync(old, self.config)
        if needs and self.synced_once:
            self.pending_full_sync = True
        return needs

    def set_pins(self, entries: list[str] | None) -> bool:
        return self.save_sync_filter("pinned_revisions", entries)

    def set_includes(self, entries: list[str] | None) -> bool:
        return self.save_sync_filter("include_paths", entries)

    def set_excludes(self, entries: list[str] | None) -> bool:
        return self.save_sync_filter("exclude_paths", entries)

    def deleted_records(self) -> list[dict[str, Any]]:
        """The ``deleteRecord`` events sent so far: the message the indexing side turns into removing a record's vectors."""
        return [m for _, m in self.producer.history if isinstance(m, dict) and m.get("eventType") == "deleteRecord"]

    def set_indexing(self, **values: bool) -> None:
        self.config["filters"]["indexing"]["values"] = {
            k: {"operator": "is", "type": "boolean", "value": v} for k, v in values.items()}
        if self.synced_once:
            self.pending_full_sync = True

    def trash(self, on: bool = True) -> None:
        assert self.config_service is not None
        # Written for both values: the flag is on by default (#7620), so a world with no entry has the trash on.
        self.config_service.platform = {"featureFlags": {"ENABLE_SOFT_DELETE": on}}

    async def start(self) -> GitHubTeamsConnector:
        if self.config_service is None:
            self.config_service = ConfigService(self.connector_id, self.config)
            self.trash(self.soft_delete)
            self.processor.config_service = self.config_service
        connector = GitHubTeamsConnector(self.logger, self.processor, self.store, self.config_service,
                                         self.connector_id, "team", self.creator_id)
        assert await connector.init() is True, self.logs.text()[-2000:]
        if getattr(self, "git_host", None) is not None:
            self._use_git_mode(connector)
        # Whatever the mode, the connector's git is the guard (loopback only, violations recorded).
        if getattr(self, "guard_git", None):
            connector.repos.git.git_bin = self.guard_git
        if getattr(self, "git_host", None) is None:
            # Without a git host of its own the connector's git mode must stay off: it would fetch from the real github.com
            # (with the simulator's token) and the outcome would depend on the internet. Per-file REST is the simulator's.
            connector.repos.git.mode = "api"
        self.connector = connector
        return connector

    # ------------------------------------------------------------------ running

    async def index(self) -> None:
        """What the indexing service does between syncs: stream every record a
        newRecord/updateRecord/reindexRecord event named, unless its indexing is off.
        A failed stream is left for indexing to retry (recorded, not raised)."""
        assert self.connector is not None
        events, self.producer.events = self.producer.events, []
        ids: list[str] = []
        for _, m in events:
            if isinstance(m, dict) and m.get("eventType") in ("newRecord", "updateRecord", "reindexRecord"):
                rid = (m.get("payload") or {}).get("recordId")
                if rid and rid not in ids:
                    ids.append(rid)
        for rid in ids:
            record = await self.graph.get_record_by_id(rid)
            if record is None or getattr(record, "indexing_status", None) == "AUTO_INDEX_OFF":
                continue
            if getattr(record, "mime_type", None) == "text/directory" or getattr(record, "is_file", True) is False:
                continue
            try:
                response = await self.connector.stream_record(record)
                body = b"".join([c if isinstance(c, bytes) else c.encode() async for c in response.body_iterator])
            except Exception as e:
                self.index_failures.append((rid, repr(e)[:200]))
                continue
            # What the indexing service writes back once a record is processed.
            vrid = getattr(record, "virtual_record_id", None) or f"vrid-{rid}"
            if record.record_type in ("TICKET", "PULL_REQUEST"):
                self.stored[vrid] = {"block_containers": json.loads(body)}
                await self.graph.batch_upsert_nodes(
                    [{"id": vrid, "orgId": self.org_id, "virtualRecordId": vrid, "record_doc_id": f"doc-{vrid}", "fileSizeBytes": 10}],
                    CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value)
            await self.graph.update_node(rid, CollectionNames.RECORDS.value, {
                "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED", "virtualRecordId": vrid,
                "lastIndexTimestamp": get_epoch_timestamp_in_ms()})

    async def sync(self, *, full: bool = False, expect_error: bool = False,
                   index: bool = True) -> BaseException | None:
        if self.connector is None:
            await self.start()
        assert self.connector is not None
        self.gh.tick(180)  # syncs are minutes apart
        self.creator_was_listed = self.creator_was_listed or self.creator_listed()
        full, self.pending_full_sync, self.synced_once = full or self.pending_full_sync, False, True
        # A full sync as the product runs one (EventService, then sync_runner): the sync
        # points go first; links are not deleted up front. The processor notes what the
        # sync writes, and only a sync that ran to the end unlinks what it did not write.
        processor, seen = None, None
        if full:
            await self.graph.delete_sync_points_by_connector_id(connector_id=self.connector_id)
            processor, seen = sync_runner._begin_full_sync_run(self.connector, self.connector_id)
        try:
            incomplete: IncompleteSyncError | None = None
            try:
                await self.connector.run_sync()
            except IncompleteSyncError as exc:
                incomplete = exc  # ran to the end: the runner still settles the full sync, then fails the run
            if seen is not None:
                settled = await sync_runner._unlink_what_full_sync_missed(
                    self.connector, self.connector_id, self.graph, self.logger, seen
                )
                if incomplete is None:
                    assert settled, "the unlink after the full sync failed"
                elif not settled:
                    self.pending_full_sync = True  # the one retry an incomplete full sync owes
            if incomplete is not None:
                raise incomplete
        except Exception as exc:
            if full and not isinstance(exc, IncompleteSyncError):
                self.pending_full_sync = True  # cut short: the runner owes the next sync in full
            await self._drain()
            if index:
                await self.index()
            if expect_error:
                return exc
            raise
        finally:
            if seen is not None:
                processor.end_full_sync_run(self.connector_id, seen)
        await self._drain()
        if index:
            await self.index()
        if expect_error:
            raise AssertionError("the sync reported success")
        return None

    async def _drain(self) -> None:
        assert self.connector is not None
        task = getattr(self.connector.repos.timestamps, "_task", None)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    async def restart(self) -> None:
        if self.connector is not None:
            await self.connector.cleanup()
        self.connector = None
        await self.start()

    # ------------------------------------------------------------------ reading PipesHub

    async def record_docs(self, **filters: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        docs = await self.graph.get_nodes_by_filters(
            CollectionNames.RECORDS.value, {"connectorId": self.connector_id, **filters})
        return [{**d, "id": d.get("id") or d.get("_key")} for d in docs]

    async def live_docs(self) -> dict[str, dict[str, Any]]:
        return {d["externalRecordId"]: d for d in await self.record_docs()
                if not d.get("isPlaceholder") and not d.get("isDeleted")}

    async def by_type(self, record_type: str) -> dict[str, dict[str, Any]]:
        return {k: d for k, d in (await self.live_docs()).items() if d.get("recordType") == record_type}

    async def names(self, record_type: str = "TICKET") -> list[str]:
        return sorted(str(d.get("recordName")) for d in (await self.by_type(record_type)).values())

    async def record(self, external_id: str) -> Record | None:
        return await self.processor.get_record_by_external_id(self.connector_id, external_id)

    async def visible_to(self, email: str) -> set[str]:
        docs = await self.record_docs()
        by_id = {d["id"]: d["externalRecordId"] for d in docs}
        allowed = await self.graph.filter_accessible_record_ids(list(by_id), self.users[email], self.org_id)
        return {by_id[i] for i in allowed if i in by_id}

    async def groups(self) -> dict[str, dict[str, Any]]:
        docs = await self.graph.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self.connector_id})
        return {d["externalGroupId"]: d for d in docs if not d.get("isDeletedAtSource")}

    # ------------------------------------------------------------------ GitHub's answer

    def tree(self, repo: Repo) -> dict[str, bytes]:
        """The files of the branch the connector is set to sync."""
        head = repo.head(self.branch)
        return head.tree if head else {}

    def creator_listed(self) -> bool:
        """Whether the user sync shows the creator's email on an account that can hold access: as a public or a
        verified-domain email of an org member or of an outside collaborator. Such a creator has their own account
        and is never linked; once shown, the connector's listed-authenticators marker keeps them unlinked."""
        principals: list[User] = []
        for org in self.gh.orgs.values():
            principals += [self.gh.users[uid] for uid in org.members]
            for repo in self.gh.repos.values():
                if repo.owner is org:
                    principals += [self.gh.users[uid] for uid in repo.collaborators]
        return any(self.creator_email in (u.email, u.corporate_email) for u in principals)

    def gh_user(self, email: str) -> User | None:
        for u in self.gh.users.values():
            if email in (u.email, u.corporate_email):
                return u
        return None

    def _item(self, external_id: str) -> tuple[Repo | None, Any]:
        """(repo, item) for an issue, PR, code path or attachment; item None = gone."""
        gh = self.gh
        head, _, rest = external_id.lstrip("/").partition("/")
        if head.isdigit():
            repo = gh.repos.get(int(head))
            if repo is None or repo.deleted:
                return repo, None
            kind, _, tail = rest.partition("/")
            if kind == "issues":
                if not repo.has_issues:  # GitHub hides every issue (410) while they are off
                    return repo, None
                issue = repo.issues.get(int(tail))
                return repo, issue if issue and not issue.deleted and issue.transferred_to is None else None
            if kind == "pull":
                if not repo.has_pull_requests:  # GitHub hides every pull request (404) while they are off
                    return repo, None
                return repo, repo.pulls.get(int(tail))
            tree = self.tree(repo)
            if kind == "blob":
                return repo, tail if tail in tree else None
            if kind == "tree":
                return repo, tail if any(p.startswith(tail + "/") for p in tree) else None
        return None, None

    def attachment_owners(self, url: str) -> list[Any]:
        """Live issues and PRs whose text links the upload."""
        owners = []
        for repo in self.gh.repos.values():
            if repo.deleted:
                continue
            items: list[Any] = [i for i in repo.issues.values()
                                if repo.has_issues and not i.deleted and i.transferred_to is None]
            items += list(repo.pulls.values()) if repo.has_pull_requests else []
            for item in items:
                texts = [item.body or "", *(c.body for c in item.comments)]
                texts += [c.body for c in getattr(item, "review_comments", [])]
                texts += [r.body for r in getattr(item, "reviews", [])]
                if any(url in t for t in texts):
                    owners.append(item)
        return owners

    def _truth(self, viewer: User | None, doc: dict[str, Any]) -> bool | None:
        """Would GitHub show this record to ``viewer``? None = gone or out of scope."""
        external_id = doc["externalRecordId"]
        if doc.get("recordType") == "FILE" and external_id.startswith("https://"):
            url, _, parent = external_id.partition("#")
            owners = [o for o in self.attachment_owners(url) if o.repo.id in self.scope]
            if parent:
                owners = [o for o in owners if f"{o.repo.id}/{'pull' if isinstance(o, PullRequest) else 'issues'}/{o.number}" == parent]
            if not owners:
                return None
            return any(self._readable(viewer, o.repo) for o in owners)
        repo, item = self._item(external_id)
        if repo is None or item is None or repo.id not in self.scope:
            return None
        return self._readable(viewer, repo)

    def _readable(self, viewer: User | None, repo: Repo) -> bool:
        # A public repository is readable by anyone with a GitHub account; a PipesHub user
        # without one (no viewer) reads nothing, as for any content open to anyone.
        return (repo.visibility == "public" and viewer is not None) or self.gh.can_read(viewer, repo)

    async def diff(self, emails: list[str] | None = None, *, check_missing: bool = True) -> Diff:
        gh, out = self.gh, Diff()
        docs = await self.live_docs()
        if check_missing:
            for rid in self.scope:
                repo = gh.repos.get(rid)
                if repo is None or repo.deleted:
                    continue
                for issue in (repo.issues.values() if repo.has_issues else ()):
                    if not issue.deleted and issue.transferred_to is None and f"{rid}/issues/{issue.number}" not in docs:
                        out.missing.append(f"issue {repo.name}#{issue.number}")
                for pr in (repo.pulls.values() if repo.has_pull_requests else ()):
                    if f"{rid}/pull/{pr.number}" not in docs:
                        out.missing.append(f"pr {repo.name}#{pr.number}")
                for path in self.tree(repo):
                    if f"/{rid}/blob/{path}" not in docs:
                        out.missing.append(f"file {repo.name}:{path}")
        for external_id, doc in docs.items():
            if self._truth(None, doc) is None:
                out.stale.append(f"{doc.get('recordType')}:{doc.get('recordName', external_id)}")
        token_user = self.gh.token_user(self.gh.sync_token)
        creator_unlisted = not (self.creator_was_listed or self.creator_listed())
        for email in emails or list(self.users):
            seen = await self.visible_to(email)
            viewer = self.gh_user(email)
            # The user who connected the connector also reads what its GitHub account reads (the
            # product's authenticatedAs link), unless the user sync showed them an account of their own.
            linked = token_user if email == self.creator_email and creator_unlisted else None
            for external_id, doc in docs.items():
                truth = self._truth(viewer, doc) or (linked is not None and self._truth(linked, doc))
                name = f"{doc.get('recordType')}:{doc.get('recordName', external_id)}"
                if external_id in seen and not truth:
                    out.over.append((email, name))
                if truth and external_id not in seen:
                    out.under.append((email, name))
        return out

    # ------------------------------------------------------------------ content

    async def typed(self, external_id: str) -> Record:
        """The record as the stream route loads it (``get_record_by_id``: the typed record)."""
        base = await self.record(external_id)
        assert base is not None, f"{external_id} is not indexed"
        record = await self.graph.get_record_by_id(base.id)
        assert record is not None
        return record

    async def stream(self, external_id: str) -> bytes:
        assert self.connector is not None
        record = await self.typed(external_id)
        response = await self.connector.stream_record(record)
        chunks = [chunk async for chunk in response.body_iterator]
        return b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks)

    async def stream_text(self, external_id: str) -> str:
        body = await self.stream(external_id)
        try:
            container = json.loads(body)
        except ValueError:
            return body.decode(errors="replace")
        parts = [str(group.get("data") or "") for group in container.get("block_groups", [])]
        parts += [str(block.get("data") or "") for block in container.get("blocks", [])]
        return "\n".join(parts)

    async def checkpoint(self, group: str) -> dict[str, Any]:
        from app.connectors.core.base.sync_point.sync_point import (
            generate_record_sync_point_key,
        )
        assert self.connector is not None
        key = generate_record_sync_point_key(Connectors.GITHUB_TEAMS.value, group, "")
        return await self.connector.record_sync_point.read_sync_point(key) or {}

    def api_calls(self, *, since: int = 0, resource: str | None = None) -> list[Any]:
        return [c for c in self.gh.calls[since:] if resource is None or c.resource == resource]

    # ------------------------------------------------------------------ teardown

    async def destroy(self) -> None:
        # The graph connection is closed whatever an earlier step raised (a setup that failed half way calls this too).
        try:
            sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard(self.connector_id)
            if self.connector is not None:
                with contextlib.suppress(Exception):
                    await self.connector.cleanup()
            await self.api.stop()
            if getattr(self, "git_host", None) is not None:
                await self.git_host.stop()
                shutil.rmtree(self.git_root, ignore_errors=True)
            await remove_owned(self.graph, self.org_id, self.connector_id)
        finally:
            disconnect = getattr(self.graph, "disconnect", None)
            if disconnect is not None:
                await disconnect()


def acme(gh: GitHub) -> dict[str, Any]:
    """A small ordinary org: an owner (the sync account), two members, an outside
    collaborator, a team, and one private repository."""
    admin = gh.add_user("admin", "admin@acme.com")
    alice = gh.add_user("alice", "alice@acme.com")
    bob = gh.add_user("bob", "bob@acme.com")
    olga = gh.add_user("olga", "olga@contractor.io")
    org = gh.add_org("acme", owners=[admin], members=[alice, bob], base_permission=None)
    gh.set_sync_account(admin)
    core = gh.add_team(org, "core", [alice])
    repo = gh.add_repo(org, "widgets", files={"README.md": "# widgets\n", "src/app.py": "print('hi')\n"})
    core.repo_roles[repo.id] = "write"
    repo.collaborators[olga.id] = "read"
    return {"admin": admin, "alice": alice, "bob": bob, "olga": olga, "org": org, "core": core, "repo": repo}


__all__ = ["Diff", "Issue", "PullRequest", "Repo", "User", "World", "acme", "Behaviour"]
