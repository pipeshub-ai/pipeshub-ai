"""The GitHub connector's git mode: listing and content of a code repository from git smart HTTP.

``GitSync`` is what ``ReposSync`` asks first. Each entry point answers ``None`` when git mode is not available (the
kill switch ``GITHUB_FULL_SYNC_CONTENT_SOURCE=api``, a failed startup probe, a listing that git could not produce), and
the caller then runs the per-file REST path it always had. A full sync here:

1. refreshes the tree-only listing repository (one shallow fetch, ``refs/pipeshub/synced`` as negotiation tip) and
   streams ``ls-tree`` into the run's ``RepoIndex``; folders are persisted as they stream;
2. pages the stored records into the index, classifies every kept entry with the processor's own publish rule (D1), and
   persists what needs no content at once;
3. prices the remaining held blobs (D2): git when sooner and cheaper than one REST call per blob, else the records are
   persisted and the content is read by REST at index time, as before;
4. for git, fetches the held blobs by sha in chunks sized from measured disk and memory, and persists each chunk's
   records only after its blobs are in ``content.git`` (so a record never names content that is not there);
5. prunes what the listing no longer has.

Before every persist the three stop signals are checked again (a connector deleted mid-fetch gets no record after its
delete). Everything read from a repository is hostile: git runs through the shared spawn chain, and no blob is ever
read from the listing repository.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache import layout, lifecycle
from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.probe import probe_git_mode
from app.connectors.core.base.content_cache.publish_rule import would_publish_for
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.rss_ledger import RssLedger, RssModel
from app.connectors.core.base.content_cache.size_budget import (
    BOOTSTRAP_P99,
    BootstrapRss,
    chunk_floor,
    measure_budget,
)
from app.connectors.core.base.content_cache.source_choice import (
    AccountWindow,
    DeltaRates,
    GitRates,
    LedgerUnavailable,
    ObservedRates,
    OwedLedger,
    SourceInputs,
    choose_delta,
    choose_source,
)
from app.connectors.core.base.content_cache.tombstone import (
    Tombstones,
    default_cache_root,
)
from app.connectors.core.base.content_cache.types import (
    Budget,
    Decision,
    HeldBlob,
    KeptEntry,
    RepoKey,
    StopReason,
    StoredRow,
    encode_path,
)
from app.connectors.sources.github_teams.constants import CODE_FILE_MAX_SIZE_BYTES
from app.connectors.sources.github_teams.git_source import (
    FetchStopped,
    GitFetchRunner,
    ListingCounts,
    ListingError,
    ListingRepo,
    StepKind,
    content_steps,
    index_listing,
    map_diff,
)
from app.connectors.sources.github_teams.models import (
    blob_external_id,
    path_from_external_id,
)
from app.services.graph_db.common.record_visibility import RecordVisibility

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from app.connectors.sources.github_teams.repos import ReposSync
    from app.models.entities import Record
    from app.sources.external.github.github_async import GhObject

logger = logging.getLogger(__name__)

MODE_ENV: Final = "GITHUB_FULL_SYNC_CONTENT_SOURCE"
SCRATCH_ENV: Final = "PIPESHUB_CONNECTOR_SCRATCH_DIR"
MAX_BYTES_ENV: Final = "PIPESHUB_CONNECTOR_CACHE_MAX_BYTES"
WATCH_TICK_S: Final = 1.0
PENDING: Final = frozenset({"NOT_STARTED", "QUEUED", "IN_PROGRESS", "PAUSED"})
PRUNE_BATCH: Final = 2000
# Bootstrap rates until this process has observed its own (Spike 1: want-mode pack is about 2.4x the blob bytes).
BOOTSTRAP_GIT: Final = GitRates(connect_s=1.0, build_s=0.5, throughput_bps=20e6, want_factor=2.4, requests_per_chunk=1)
DELTA_BOOTSTRAP: Final = DeltaRates(delta_per_path_s=0.02, full_listing_s=10.0, full_per_path_s=0.0002)
_TERMINAL_UNKNOWN_TOTAL: Final = 100_000


class _Run:
    """One repository sync's stop channel: the registry's event, the watchdog's verdict, and the groups it may kill."""

    def __init__(self, registry: lifecycle.FetchRegistry, key: RepoKey) -> None:
        self.key = key
        self._event = registry.register(key, os.getpid(), 0)
        self._registry = registry
        self.verdict: StopReason | None = None
        self.owners: dict[Path, owner_mod.OwnerFile] = {}
        self.task: asyncio.Task[Any] | None = None

    def reason(self) -> StopReason | None:
        return self.verdict or self._event.reason()

    def on_spawn(self, directory: Path, pid: int) -> None:
        target = directory.parent if directory.name == "repo" else directory
        owner = lifecycle.record_group(target, pid, tick_s=WATCH_TICK_S)
        self.owners[layout.owner_file(target)] = owner

    def kill_groups(self) -> None:
        for owner in list(self.owners.values()):
            owner_mod.kill_owned_group(owner)

    def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
        self._registry.deregister(self.key)


@dataclass(slots=True)
class SyncStats:
    chunks: int = 0
    rest: int = 0
    deferred: int = 0
    persisted: int = 0
    source: str = "none"


class GitSync:
    def __init__(
        self,
        repos: ReposSync,
        *,
        cache_root: Path | None = None,
        scratch_root: Path | None = None,
        git_bin: str | None = None,
        ca_file: str | None = None,
        remote_for: Callable[[GhObject], GitRemote] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.r = repos
        self.c: Any = repos.c  # the connector (a cycle with repos.py keeps it out of the type graph)
        self.mode = (env.get(MODE_ENV) or "auto").strip().lower()
        if self.mode not in {"auto", "git", "api"}:
            self.mode = "auto"
        self.cache_root = cache_root or default_cache_root()
        self.scratch = scratch_root or Path(env.get(SCRATCH_ENV) or tempfile.gettempdir())
        self.git_bin = git_bin or "git"
        self.ca_file = ca_file
        self._remote_for = remote_for
        raw_cap = env.get(MAX_BYTES_ENV, "").strip()
        self.cap_bytes = int(raw_cap) if raw_cap.isdigit() else None
        self.registry = lifecycle.FetchRegistry()
        self.tombstones = Tombstones(self.cache_root)
        self.rates = ObservedRates()
        boot = BootstrapRss()
        self.rss_model = RssModel(boot.a, boot.b, boot.c)
        self._runs: dict[RepoKey, _Run] = {}
        self._repos: dict[RepoKey, GhObject] = {}
        self._enabled: bool | None = None
        self._content: ContentCache | None = None
        self._ledger: RssLedger | None = None
        self._last_paths: dict[RepoKey, int] = {}
        self.stats = SyncStats()

    # -- availability -------------------------------------------------------------------------------------------------
    async def enabled(self) -> bool:
        """False under the kill switch, or when a startup probe fails: git mode then fails closed to per-file REST."""
        if self.mode == "api":
            return False
        if self._enabled is None:
            result = await probe_git_mode(self.git_bin)
            self._enabled = result.ok
            if not result.ok:
                logger.warning("github.git_mode.closed reason=%s", result.reason)
            else:
                with contextlib.suppress(OSError):
                    self.cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    self.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        return self._enabled

    def _mode(self) -> Literal["auto", "git", "api"]:
        return "git" if self.mode == "git" else "api" if self.mode == "api" else "auto"

    def key_of(self, repo_id: int | str) -> RepoKey:
        return RepoKey(str(self.c.data_entities_processor.org_id), str(self.c.connector_id), str(repo_id))

    def _remote(self, repo: GhObject) -> GitRemote:
        if self._remote_for is not None:
            return self._remote_for(repo)
        client = self.c.external_client
        base = None
        with contextlib.suppress(Exception):
            base = client.client.get_base_url()
        web = "https://github.com"
        if base and "api.github.com" not in base:
            web = base.split("/api/")[0].rstrip("/")
        return GitRemote(f"{web}/{repo.full_name}.git", client.get_token())

    @property
    def ledger(self) -> RssLedger:
        if self._ledger is None:
            self._ledger = RssLedger(self.cache_root / ".rss-ledger")
        return self._ledger

    @property
    def content(self) -> ContentCache:
        if self._content is None:
            async def remote_for(key: RepoKey) -> GitRemote:
                return self._remote(self._repos[key])

            self._content = ContentCache(
                self.cache_root, remote_for, git_bin=self.git_bin, ca_file=self.ca_file, ledger=self.ledger, rss=self.rss_model,
                on_spawn=self._spawn_hook,
            )
        return self._content

    def _spawn_hook(self, directory: Path, pid: int) -> None:
        """Records the git group in the owner file of the directory it works in, for the run that owns that repository."""
        for key, run in self._runs.items():
            if layout.repo_dir(self.cache_root, key) in directory.parents:
                run.on_spawn(directory, pid)

    def _listing(self, repo: GhObject) -> ListingRepo:
        runner = GitFetchRunner(
            self.git_bin, self._remote(repo).url, lambda: self._remote(repo).token, self.cache_root / ".git-home",
            on_spawn=self._spawn_hook, ca_file=self.ca_file,
        )
        return ListingRepo(self.cache_root, runner, git_bin=self.git_bin, home=self.cache_root / ".git-home", claim=lifecycle.claim)

    # -- the stop channel -----------------------------------------------------------------------------------------------
    async def _app_status(self) -> str | None:
        graph = getattr(self.c.data_entities_processor.data_store_provider, "graph_provider", None)
        if graph is None:
            return "ACTIVE"
        doc = await graph.get_document(self.c.connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if doc is None:
            from app.connectors.services.connector_intents import exists_in_any_org

            return "ACTIVE" if await exists_in_any_org(graph, self.c.connector_id) else None
        return doc.get("status") or "ACTIVE"

    def _start(self, key: RepoKey) -> tuple[_Run, lifecycle.Watchdog]:
        run = _Run(self.registry, key)
        self._runs[key] = run
        owner = owner_mod.new_owner(tick_s=WATCH_TICK_S)
        watchdog = lifecycle.Watchdog(key, owner, run, self.tombstones, self._app_status, run.kill_groups)

        async def watch() -> None:
            while True:
                reason = await watchdog.tick()
                for path, held in list(run.owners.items()):
                    with contextlib.suppress(OSError):
                        run.owners[path] = await asyncio.to_thread(owner_mod.beat, path, held)
                if reason is not None:
                    run.verdict = reason
                    run.kill_groups()
                    return
                await asyncio.sleep(WATCH_TICK_S)

        run.task = asyncio.ensure_future(watch())
        return run, watchdog

    def _finish(self, run: _Run) -> None:
        run.close()
        self._runs.pop(run.key, None)

    @staticmethod
    async def _gate(run: _Run, watchdog: lifecycle.Watchdog) -> None:
        reason = run.reason() or await watchdog.check()
        if reason is not None:
            raise FetchStopped(reason)

    # -- housekeeping ---------------------------------------------------------------------------------------------------
    async def sweep(self) -> None:
        """Remove what dead processes and gone connectors left behind. Never fails a sync."""
        if not await self.enabled():
            return
        from app.connectors.core.base.content_cache.sweeper import Sweeper

        async def live(org: str, connector: str) -> str | None:
            graph = getattr(self.c.data_entities_processor.data_store_provider, "graph_provider", None)
            if graph is None:
                return "ACTIVE"
            doc = await graph.get_document(connector, CollectionNames.APPS.value, raise_on_error=True)
            if doc is None:
                from app.connectors.services.connector_intents import exists_in_any_org

                return "ACTIVE" if await exists_in_any_org(graph, connector) else None
            return doc.get("status") or "ACTIVE"

        try:
            await Sweeper(self.cache_root, scratch=self.scratch, ledger=self.ledger).run_once(time.time(), live)
        except Exception as exc:
            logger.warning("github.git_mode.sweep_failed error_class=%s", type(exc).__name__)

    async def close(self) -> None:
        if self._content is not None:
            await self._content.close()

    # -- full sync ------------------------------------------------------------------------------------------------------
    async def full_sync(self, repo: GhObject, head_sha: str) -> bool | None:
        """True / False: git mode ran to its end (False: the checkpoint must not advance). None: use the REST path."""
        if not await self.enabled():
            return None
        key = self.key_of(repo.id)
        run, watchdog = self._start(key)
        try:
            return await self._full_sync(repo, head_sha, key, run, watchdog)
        except FetchStopped as stopped:
            logger.info("github.git_sync.stopped reason=%s", stopped.reason.value)
            return False
        except ListingError as err:
            logger.warning("github.git_sync.listing_failed kind=%s", err.failure.kind)
            return False if err.failure.kind == "stopped" else None
        except Exception as exc:  # fail closed: whatever git mode could not do, the per-file path still can
            logger.warning("github.git_sync.failed error_class=%s", type(exc).__name__, exc_info=True)
            return None
        finally:
            self._finish(run)

    async def _full_sync(
        self, repo: GhObject, head_sha: str, key: RepoKey, run: _Run, watchdog: lifecycle.Watchdog
    ) -> bool:
        r = self.r
        listing_repo = self._listing(repo)
        started = time.monotonic()
        listing = await listing_repo.refresh(key, head_sha, stop=run)
        await self.sweep()
        index = RepoIndex(self.scratch / f"index.{uuid.uuid4().hex}.sqlite")
        try:
            counts = ListingCounts()
            folders: set[str] = set()
            code_on, tests_on = r._code_files_indexing_enabled(), r._test_files_indexing_enabled()

            def keep_path(raw: bytes) -> bool:
                return r._keeps_file(encode_path(raw).decode("utf-8"))

            for batch in index_listing(listing_repo.list_tree(listing), index, keep_path, counts):
                await self._gate(run, watchdog)
                kept = [(p, s) for p, s in batch if r._keeps_folder(p)]
                folders.update(p for p, _ in kept)
                if not await self._persist_folders(repo, kept, code_on=code_on):
                    return False
                await asyncio.sleep(0)
            self.rates.observe("listing_s", time.monotonic() - started)
            stored_folders = await self._page_stored(repo, index)
            index.mark_complete()
            self._last_paths[key] = counts.kept + counts.folders
            logger.info(
                "github.git_sync.listed folders=%d kept=%d excluded=%d gitlinks=%d",
                counts.folders, counts.kept, counts.excluded, counts.gitlinks,
            )

            await self._evict_terminal(key, index)
            ok = await self._classify_and_persist(repo, head_sha, key, index, run, watchdog, code_on=code_on, tests_on=tests_on)
            if not ok:
                return False
            await self._gate(run, watchdog)
            return await self._prune(repo, index, counts.kept, folders, stored_folders)
        finally:
            index.remove()

    async def _persist_folders(self, repo: GhObject, folders: list[tuple[str, str]], *, code_on: bool) -> bool:
        r = self.r
        levels: dict[int, list[tuple[str, str]]] = {}
        for path, sha in folders:
            levels.setdefault(path.count("/"), []).append((path, sha))
        ok = True
        for _depth, items in sorted(levels.items()):
            ok = await r._process_records([r._build_folder_record(repo, p, s, code_on) for p, s in items]) and ok
        return ok

    async def _page_stored(self, repo: GhObject, index: RepoIndex) -> dict[str, str]:
        """Page every stored record of the repository into the index; returns ``{folder path: record id}``."""
        c = self.c
        group = f"{repo.id}-code-repository"
        org = str(c.data_entities_processor.org_id)
        folders: dict[str, str] = {}
        tree_prefix = f"/{repo.id}/tree/"
        # Trashed first: a live record at the same path replaces it in the index (one row per path).
        for visibility in (RecordVisibility.DELETED, RecordVisibility.LIVE):
            after: str | None = None
            while True:
                page = await c.data_entities_processor.get_records_in_record_group(
                    connector_id=c.connector_id, external_group_id=group, limit=500, after_key=after, visibility=visibility,
                )
                if not page:
                    break
                rows: list[StoredRow] = []
                for rec in page:
                    external = getattr(rec, "external_record_id", None) or ""
                    path = getattr(rec, "file_path", None) or path_from_external_id(repo.id, external)
                    if not path:
                        continue
                    if external.startswith(tree_prefix):
                        folders[path] = rec.id
                        continue
                    rows.append(
                        StoredRow.from_record(
                            rec, path.encode("utf-8"), org_id=org, external_id=blob_external_id(repo.id, path)
                        )
                    )
                index.add_stored(rows)
                if len(page) < 500:
                    break
                after = page[-1].id
        return folders

    async def _evict_terminal(self, key: RepoKey, index: RepoIndex) -> None:
        """Drop the packs of earlier chunks whose records are all past indexing (or no longer stored)."""
        cache = self.content
        for pack in cache.pack_members(key):
            paths = [p.encode("utf-8") for p in pack.record_ids]
            status = index.stored_statuses(paths)
            if all(path not in status or status[path] not in PENDING for path in paths):
                await cache.evict_packs(key, [pack.pack])

    def _incoming(self, repo: GhObject, head_sha: str, *, code_on: bool, tests_on: bool) -> Callable[[KeptEntry], Record]:
        r = self.r

        def build(kept: KeptEntry) -> Record:
            return r._build_code_file_record(repo, kept.path.decode("utf-8"), kept.sha, code_on, tests_on, commit_sha=head_sha)

        return build

    async def _classify_and_persist(
        self, repo: GhObject, head_sha: str, key: RepoKey, index: RepoIndex, run: _Run, watchdog: lifecycle.Watchdog,
        *, code_on: bool, tests_on: bool,
    ) -> bool:
        r = self.r
        build = self._incoming(repo, head_sha, code_on=code_on, tests_on=tests_on)
        now: list[KeptEntry] = []
        ok = True
        for decision, item in index.classify(would_publish_for(build)):
            if decision is Decision.PERSIST_NOW:
                assert isinstance(item, KeptEntry)
                now.append(item)
                if len(now) >= self.c.batch_size * 4:
                    await self._gate(run, watchdog)
                    ok = await r._process_records([build(k) for k in now]) and ok
                    now = []
        if now:
            await self._gate(run, watchdog)
            ok = await r._process_records([build(k) for k in now]) and ok
        n_need, n_known, known_bytes = index.held_stats()
        if n_need == 0:
            return ok
        source = await self._choose(repo, key, index, n_need, n_known, known_bytes)
        self.stats.source = source
        logger.info("github.git_sync.content_source source=%s held=%d", source, n_need)
        if source == "api":
            for batch in index.iter_held_paths():
                await self._gate(run, watchdog)
                ok = await r._process_records([build(KeptEntry(h.path, h.sha, 0o100644)) for h in batch]) and ok
            await self._owed(repo, key, n_need, persisted=True)
            return ok
        return await self._git_content(repo, head_sha, key, index, run, watchdog, code_on=code_on, tests_on=tests_on) and ok

    async def _git_content(
        self, repo: GhObject, head_sha: str, key: RepoKey, index: RepoIndex, run: _Run, watchdog: lifecycle.Watchdog,
        *, code_on: bool, tests_on: bool,
    ) -> bool:
        r = self.r
        self._repos[key] = repo
        complete = True

        def members_for(shas: Iterable[str]) -> dict[str, list[str]]:
            found: dict[str, list[str]] = {}
            for held in index.held_paths(list(shas)):
                found.setdefault(held.sha, []).append(held.path.decode("utf-8"))
            return found

        def measure() -> Budget:
            return measure_budget(
                self.cache_root, concurrent_fetches=1, ledger=self.ledger, cap_bytes=self.cap_bytes,
                used_bytes=_tree_bytes(self.cache_root) if self.cap_bytes is not None else 0,
            )

        started = time.monotonic()
        steps = content_steps(
            self.content, key, index.held(), measure=measure, blob_cap=chunk_floor(None, all_measured=False),
            oversize_above=CODE_FILE_MAX_SIZE_BYTES, stop=run, members_for=members_for, p99=BOOTSTRAP_P99,
            silence_s=120.0,
        )
        async with contextlib.aclosing(steps):
            async for step in steps:
                await self._gate(run, watchdog)
                self.stats.chunks += 1
                logger.info("github.git_sync.chunk kind=%s reason=%s failure=%s blobs=%d", step.kind.value, step.reason, step.failure, len(step.shas))
                if step.kind is StepKind.DEFERRED:
                    self.stats.deferred += len(step.shas)
                    complete = False
                    continue
                if step.kind is StepKind.REST:
                    self.stats.rest += len(step.shas)
                if step.sizes:
                    index.set_sizes(step.sizes.items())
                records = []
                for held in index.held_paths(list(step.shas)):
                    size = step.sizes.get(held.sha)
                    records.append(
                        r._build_code_file_record(
                            repo, held.path.decode("utf-8"), held.sha, code_on, tests_on, size=size, commit_sha=head_sha
                        )
                    )
                if not await r._process_records(records):
                    complete = False
                self.stats.persisted += len(records)
        elapsed = max(time.monotonic() - started, 1e-3)
        self.rates.observe("sync_s", elapsed)
        return complete

    async def _choose(self, repo: GhObject, key: RepoKey, index: RepoIndex, n_need: int, n_known: int, known: int) -> str:
        """D2: git when it is sooner and cheaper than one REST call per held blob; the account's owed calls count."""
        window = self._account_window()
        outstanding = await self._outstanding(window)
        budget = measure_budget(self.cache_root, concurrent_fetches=1, ledger=self.ledger, cap_bytes=self.cap_bytes)
        rates = GitRates(
            connect_s=self.rates.estimate("connect_s", BOOTSTRAP_GIT.connect_s),
            build_s=self.rates.estimate("build_s", BOOTSTRAP_GIT.build_s),
            throughput_bps=self.rates.estimate("throughput_bps", BOOTSTRAP_GIT.throughput_bps),
            want_factor=self.rates.estimate("want_factor", BOOTSTRAP_GIT.want_factor),
            requests_per_chunk=1,
        )
        inputs = SourceInputs(
            n_need=n_need, n_known=n_known, known_bytes=known, unknown_blob_bytes=BOOTSTRAP_P99,
            outstanding=outstanding, account=window, git=rates, budget=budget,
            fetch_anon_bytes=BootstrapRss().expected(min(n_need, 50_000), BOOTSTRAP_P99),
        )
        decision = choose_source(inputs, self._mode())
        logger.info(
            "github.git_sync.decision source=%s reason=%s t_git_s=%.1f t_api_s=%.1f chunks=%d",
            decision.source.value, decision.reason.value, decision.t_git_s, decision.t_api_s, decision.chunks,
        )
        if decision.source.value == "api":
            await self._owed(repo, key, n_need, persisted=False)
        return decision.source.value

    def _account_window(self) -> AccountWindow:
        ds = self.c.data_source
        seen = getattr(ds, "_budgets", {}).get("core") if ds is not None else None
        reserve = int(getattr(ds, "_reserve_percent", 0) or 0)
        if not seen:
            return AccountWindow(limit=5000, remaining=5000, reset_in_s=3600.0, window_s=3600.0, reserve_percent=reserve)
        limit, remaining, reset = seen
        return AccountWindow(limit, remaining, max(0.0, reset - time.time()), 3600.0, reserve)

    def _account_key(self) -> str:
        with contextlib.suppress(Exception):
            return hashlib.sha256(self.c.external_client.get_token().encode()).hexdigest()[:16]
        return "unknown"

    def _owed_ledger(self) -> OwedLedger:
        return OwedLedger(self.c.config_service, org_id=str(self.c.data_entities_processor.org_id), connector_id=str(self.c.connector_id))

    async def _outstanding(self, window: AccountWindow) -> int:
        """Calls already owed on this account by every connector. An unreadable ledger is a full window, never 0."""
        try:
            return await self._owed_ledger().sum_for_account(
                self._account_key(), str(self.c.data_entities_processor.org_id), self._count_pending,
                full_window=window.usable_per_window,
            )
        except LedgerUnavailable:
            return window.usable_per_window

    async def _count_pending(self, key: RepoKey) -> int:
        graph = getattr(self.c.data_entities_processor.data_store_provider, "graph_provider", None)
        group = await graph.get_record_group_by_external_id(key.connector_id, f"{key.repo_id}-code-repository")
        if group is None:
            return 0
        return int(
            await graph.count_nodes_by_filters(
                CollectionNames.RECORDS.value, {"recordGroupId": group.id, "orgId": key.org_id},
                {"indexingStatus": ["NOT_STARTED", "QUEUED"]},
            )
        )

    async def _owed(self, repo: GhObject, key: RepoKey, n: int, *, persisted: bool) -> None:
        with contextlib.suppress(Exception):
            await self._owed_ledger().write(self._account_key(), key, n, persisted=persisted)

    # -- prune ----------------------------------------------------------------------------------------------------------
    async def _prune(self, repo: GhObject, index: RepoIndex, kept: int, folders: set[str], stored_folders: dict[str, str]) -> bool:
        r = self.r
        blob_ids = [row.record_id for row in index.prune_set()]
        stale_folders = [(p, i) for p, i in stored_folders.items() if p not in folders]
        if kept == 0 and (blob_ids or stale_folders):
            logger.error("github.git_sync.prune_refused reason=empty_listing records=%d", len(blob_ids) + len(stale_folders))
            return True
        deepest_first = [i for _, i in sorted(stale_folders, key=lambda x: x[0].count("/"), reverse=True)]
        ordered = [*blob_ids, *deepest_first]
        if not ordered:
            return True
        logger.info("github.git_sync.pruning records=%d", len(ordered))
        for start in range(0, len(ordered), PRUNE_BATCH):
            if not await r._cascade_delete(
                repo, ordered[start : start + PRUNE_BATCH], set()):
                return False
        return True

    # -- incremental ----------------------------------------------------------------------------------------------------
    async def delta(
        self, repo: GhObject, from_sha: str, to_sha: str
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | None:
        """``(deletes, adds, modifies)`` from a shallow tree-only fetch of ``to_sha`` and ``git diff-tree`` against the
        previously synced commit. ``None``: git cannot give it (or a full sync is cheaper); the Compare path runs."""
        if not await self.enabled():
            return None
        key = self.key_of(repo.id)
        run, _watchdog = self._start(key)
        try:
            listing_repo = self._listing(repo)
            listing = await listing_repo.refresh(key, to_sha, stop=run)
            if not listing_repo.has_commit_tree(listing.version_dir, from_sha):
                return None  # the checkpoint's commit is not in this listing: Compare / tree diff decide
            deletes, adds, modifies = map_diff(listing_repo.diff_tree(listing, from_sha))
            changed = len(deletes) + len(adds) + len(modifies)
            total = self._last_paths.get(key, _TERMINAL_UNKNOWN_TOTAL)
            if choose_delta(changed, total, DELTA_BOOTSTRAP) == "full_sync":
                logger.info("github.git_sync.delta_too_large changed=%d total=%d", changed, total)
                return None
            return deletes, adds, modifies
        except FetchStopped:
            return None
        except ListingError as err:
            logger.warning("github.git_sync.delta_failed kind=%s", err.failure.kind)
            return None
        finally:
            self._finish(run)

    async def delta_content(
        self, repo: GhObject, path_to_sha: dict[str, str], head_sha: str
    ) -> dict[str, int] | None:
        """Fetches the changed blobs as blob wants (when D2 says git is cheaper) and returns ``{path: size}`` of those now
        in ``content.git``. ``None``: REST reads them at index time."""
        if not path_to_sha or not await self.enabled():
            return None
        key = self.key_of(repo.id)
        window = self._account_window()
        outstanding = await self._outstanding(window)
        budget = measure_budget(self.cache_root, concurrent_fetches=1, ledger=self.ledger, cap_bytes=self.cap_bytes)
        decision = choose_source(
            SourceInputs(
                n_need=len(path_to_sha), n_known=0, known_bytes=0, unknown_blob_bytes=BOOTSTRAP_P99, outstanding=outstanding,
                account=window, git=BOOTSTRAP_GIT, budget=budget,
                fetch_anon_bytes=BootstrapRss().expected(len(path_to_sha), BOOTSTRAP_P99),
            ),
            self._mode(),
        )
        if decision.source.value == "api":
            return None
        run, watchdog = self._start(key)
        sizes: dict[str, int] = {}
        try:
            self._repos[key] = repo
            by_sha: dict[str, list[str]] = {}
            for path, sha in path_to_sha.items():
                by_sha.setdefault(sha, []).append(path)
            held = [HeldBlob(paths[0].encode("utf-8"), sha, None, None) for sha, paths in sorted(by_sha.items())]
            steps = content_steps(
                self.content, key, held,
                measure=lambda: measure_budget(self.cache_root, concurrent_fetches=1, ledger=self.ledger, cap_bytes=self.cap_bytes),
                blob_cap=chunk_floor(None, all_measured=False), oversize_above=CODE_FILE_MAX_SIZE_BYTES, stop=run,
                members_for=lambda shas: {s: by_sha[s] for s in shas}, silence_s=120.0,
            )
            async with contextlib.aclosing(steps):
                async for step in steps:
                    await self._gate(run, watchdog)
                    for sha, size in step.sizes.items():
                        for path in by_sha[sha]:
                            sizes[path] = size
            return sizes
        except FetchStopped:
            return None
        finally:
            self._finish(run)

    # -- serving --------------------------------------------------------------------------------------------------------
    async def read_blob(self, repo_id: int, sha: str) -> bytes | None:
        """The blob from ``content.git`` (hashed against its sha), or ``None``: per-file REST serves it."""
        if self._enabled is not True and not await self.enabled():
            return None
        key = self.key_of(repo_id)
        if not (layout.content_dir(self.cache_root, key) / "HEAD").exists():
            return None
        return await self.content.read_blob(key, sha)


def _tree_bytes(path: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(base, name)).st_size
    return total


